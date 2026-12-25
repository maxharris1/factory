"""The Inbox page (#2428): every ticket waiting on Max, once, under the kind of call it waits for."""

from __future__ import annotations

import copy
import html as htmllib
import json
import os
import re
from pathlib import Path

import pytest

from lib import dashboard
from lib.dashboard import render_pages, render_static_assets
from lib.dashboard_pages import inbox, mc_shell
from lib.dashboard_pages.common import _e, ticket_page_href
from lib.dashboard_pages.machine import QUEUED
from lib.item_owner import NOTE_LIMIT
from lib.dashboard_static import read_asset
from lib.dispatch.verdict.repeat import STOP_OPTIONS
from lib.max_actions import ACTIONS, WHYS, Wait, applicable
from lib.dispatch.poll import PollLoop, sleep_on_either_clock
from lib.poll_nudge import NudgeReader
from lib.settings_apply import LocalSpool
from tests import test_dashboard_http as http_test, test_dashboard_machine as machine_test, test_dispatcher
from tests.test_dashboard_http import (  # noqa: F401  (fixtures for the #3906 act tests)
    actions_site,
    audit,
    fake_github,
    linear_act_client,
    serve_actions,
    site,
    spool,
)
from tests.dashboard_test_support import FLOOR_PAGE, POLL_HARNESS, _section, _snapshot, needs_node, run_harness

HEADING = {
    "repeat-stop": "Review stopped on a repeat",
    "question": "A question for you",
    "unsat": "A criterion in dispute",
    "stuck": "Stopped, needs a call",
    "capped": "Stopped, needs a call",
    "blocked": "Stopped, needs a call",
    "qa-parked": "QA failed on its environment",
    "awaiting-ok": "Waiting for your OK",
    "visual-qa-review": "Waiting for your OK",
    "plan-size": "A plan to approve",
}
STOPS = {"stuck", "capped", "blocked", "qa-parked"}
HOSTILE_TITLE = "<img src=x onerror=y>"
HOSTILE_REPO = "</script><script>x()</script>"


def _row(template: dict, ticket_id: str, why: str | None, *, repo: str = "acme/app", age: int | None = None,
         title: str | None = None, pr: str | None = None, source: str | None = None) -> dict:
    return dict(template, repo=repo, ticket_id=ticket_id, state="waiting-max", title=title, pr=pr, source=source,
                state_age_seconds=age, wait={"why": why, "comment_id": None, "detail": None} if why else None)


def _with_rows(seeded: dict, rows: list[dict]) -> dict:
    snapshot = copy.deepcopy(seeded)
    snapshot["tickets"] = rows
    return snapshot


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _snapshot(tmp_path_factory.mktemp("seeded"))


@pytest.fixture(scope="module")
def every_why(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    rows = [_row(template, f"W-{n}", why, age=n * 700, title=f"title {why}", pr=str(n) if n % 2 else None)
            for n, why in enumerate(WHYS, start=1)]
    rows.append(_row(template, "W-1", "stuck", repo="ACME/App", title="the duplicate"))
    rows.append(_row(template, "NO-WAIT", None, title="no wait"))
    return _with_rows(seeded, rows)


@pytest.fixture(scope="module")
def hostile(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    return _with_rows(seeded, [
        _row(template, "'1'", "question", repo=HOSTILE_REPO, title=HOSTILE_TITLE, pr='"7"', age=61),
        _row(template, "<b>2</b>", "stuck", repo=HOSTILE_REPO, title="a & b"),
    ])


@pytest.fixture(scope="module")
def github(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    return _with_rows(seeded, [
        _row(template, "111", "question", repo="MaxHarris1/Cleffy", source="#107", pr="111", age=30),
        _row(template, "5", "question", repo="maxharris1/coo", source="#5", pr="5", age=20),
        _row(template, "5", "question", repo="maxharris1/tracy-harris-coaching", pr="5", age=10),
    ])


@pytest.fixture(scope="module")
def repos(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    return _with_rows(seeded, [
        _row(template, "1", "question", repo="acme/app", age=30, title="acme question"),
        _row(template, "2", "stuck", repo="acme/app", age=20, title="acme stuck"),
        _row(template, "3", "question", repo="Other/APP", age=15, title="other question"),
        _row(template, "4", "plan-size", repo="maxharris1/coo", age=10, title="coo plan"),
        dict(_row(template, "5", "question", repo="maxharris1/driver-only", age=5, title="driver row"),
             owner={"who": "driver", "note": "hold"}),
    ])


@pytest.fixture(scope="module")
def empty(seeded: dict) -> dict:
    return _with_rows(seeded, [])


def _list(html: str) -> str:
    section = _section(html, "in-list")
    return section[section.index(">") + 1:-len("</section>")]


def _unacted(list_html: str) -> str:
    return re.sub(r'<div class="in-head-acts">.*?</div>', "", list_html)


def _groups(html: str) -> list[tuple[str, str, list[str]]]:
    found = re.findall(r'<section class="in-group" aria-label="([^"]*)">.*?<span class="in-n">([^<]*)</span>'
                       r"(.*?)</section>", _list(html), flags=re.S)
    return [(htmllib.unescape(label), count, re.findall(r'data-key="([^"]*)"', rows)) for label, count, rows in found]


def _chips(list_html: str) -> list[tuple[str, str, str]]:
    return [
        (htmllib.unescape(repo), htmllib.unescape(label), pressed)
        for repo, pressed, label in re.findall(
            r'<button class="in-filter" type="button" data-repo="([^"]*)" aria-pressed="([^"]*)">([^<]*)</button>',
            list_html,
        )
    ]


def test_each_waiting_row_appears_once_under_its_kind(every_why: dict) -> None:
    html = render_pages(every_why)["inbox.html"]
    groups = _groups(html)
    placed = {key: label for label, _, keys in groups for key in keys}
    expected = {f"acme/app#W-{n}": HEADING[why] for n, why in enumerate(WHYS, start=1) if why in HEADING}
    assert placed == expected
    assert sum(len(keys) for _, _, keys in groups) == len(expected)
    assert all(count == str(len(keys)) for _, count, keys in groups)
    for hidden in ("the duplicate", "title waiting-external", "no wait", "NO-WAIT"):
        assert hidden not in html, hidden
    assert "This screen is not built yet." not in html
    assert '<h1 class="in-h1">Inbox</h1>' in html


def test_every_why_but_waiting_external_has_one_kind() -> None:
    owners = {why: [kind for kind in inbox.KINDS if why in kind.whys] for why in WHYS}
    assert owners["waiting-external"] == []
    assert {why: [kind.heading for kind in kinds] for why, kinds in owners.items() if why != "waiting-external"} == {
        why: [heading] for why, heading in HEADING.items()}
    assert {why: kinds[0].tone for why, kinds in owners.items() if kinds} == {
        why: "stop" if why in STOPS else "wait" for why in HEADING}


def test_groups_keep_the_kinds_order_and_list_the_longest_wait_first(seeded: dict) -> None:
    template = seeded["tickets"][0]
    snapshot = _with_rows(seeded, [
        _row(template, "9", "stuck", age=10),
        _row(template, "1", "question"),
        _row(template, "2", "question", age=300),
        _row(template, "10", "question", age=300),
        _row(template, "3", "question", age=900),
        _row(template, "4", "repeat-stop", age=5),
    ])
    assert [(kind.heading, [inbox.row_key(row) for row in rows]) for kind, rows in inbox.groups(snapshot)] == [
        ("Review stopped on a repeat", ["acme/app#4"]),
        ("A question for you", ["acme/app#3", "acme/app#10", "acme/app#2", "acme/app#1"]),
        ("Stopped, needs a call", ["acme/app#9"]),
    ]


def _hold(issue: str, ref: str, kind: str = "ticket") -> dict:
    return {"repo": "acme/app", "issue": issue, "state": "waiting-blocked",
            "blocked_by": [{"kind": kind, "ref": ref, "path": "lib/x.py" if kind == "file" else None, "note": None}]}


RANKED = {"A question for you": ["acme/app#4", "acme/app#5", "acme/app#78", "acme/app#2", "acme/app#3",
                                 "acme/app#1", "acme/app#8", "acme/app#9"],
          "Stopped, needs a call": ["acme/app#10", "acme/app#11"]}


def _ranked(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    snapshot = _with_flags(_with_rows(seeded, [
        _row(template, "1", "question", age=900),
        dict(_row(template, "2", "question", age=10), urgent=True),
        dict(_row(template, "3", "question"), urgent=True),
        dict(_row(template, "4", "question", age=5), urgent=True),
        _row(template, "5", "question", age=7),
        _row(template, "78", "question", age=3, pr="78", source="#77"),
        _row(template, "8", "question", age=20),
        _row(template, "9", "question"),
        _row(template, "11", "stuck", age=500),
        _row(template, "10", "stuck", age=1),
    ]), [_flag("77", "critical-path-blocker", "gates others"), _flag("8", "ci-silent", "not a blocker")])
    snapshot["feeder"] = _feeder([_hold("50", "acme/app#4"), _hold("51", "acme/app#5", "file"),
                                  _hold("52", "acme/app#10")])
    return snapshot


def test_groups_order_critical_path_then_urgent_then_longest_wait(seeded: dict) -> None:
    snapshot = _ranked(seeded)
    assert [(kind.heading, [inbox.row_key(row) for row in rows]) for kind, rows in inbox.groups(snapshot)] == list(
        RANKED.items())
    assert [(label, keys) for label, _, keys in _groups(render_pages(snapshot)["inbox.html"])] == list(RANKED.items())


def test_a_row_reads_its_tone_id_pr_age_and_title(hostile: dict) -> None:
    rows = re.findall(r'<li class="in-row" data-key="[^"]*" tabindex="0">(.*?)</li>',_list(render_pages(hostile)["inbox.html"]))
    shown = "script&gt;#"
    assert rows == [
        '<span class="in-line"><span class="in-tone wait" aria-hidden="true"></span><span class="in-id">'
        f'{shown}&#x27;1&#x27; (PR #&quot;7&quot;)</span><span class="in-age">1m 01s</span></span>'
        '<span class="in-title">&lt;img src=x onerror=y&gt;</span>',
        '<span class="in-line"><span class="in-tone stop" aria-hidden="true"></span><span class="in-id">'
        f'{shown}&lt;b&gt;2&lt;/b&gt;</span><span class="in-age">unknown</span></span><span class="in-title">a &amp; b</span>',
    ]


def test_a_row_names_its_short_repo_and_source_issue_before_a_different_pr(github: dict) -> None:
    shown = re.findall(r'<span class="in-id">([^<]*)</span>', _list(render_pages(github)["inbox.html"]))
    assert shown == ["Cleffy#107 (PR #111)", "coo#5", "tracy-harris-coaching#5"]


def test_nothing_waiting_says_so(empty: dict) -> None:
    assert _list(render_pages(empty)["inbox.html"]) == '<p class="empty">Nothing is waiting on you.</p>'


def _script(tmp_path: Path, snapshot: dict, ids: list[str], actions: list | None = None) -> dict:
    return run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", ids,
                       actions or [])


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "hostile", "every_why", "github", "repos"])
def test_the_script_list_is_the_server_list(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    assert _script(tmp_path, snapshot, ["in-list"])["html"]["in-list"] == _list(render_pages(snapshot)["inbox.html"])


@needs_node
def test_the_script_list_matches_that_order(tmp_path: Path, seeded: dict) -> None:
    snapshot = _ranked(seeded)
    listed = _script(tmp_path, snapshot, ["in-list"])["html"]["in-list"]
    assert listed == _list(render_pages(snapshot)["inbox.html"])
    assert re.findall(r'data-key="([^"]*)"', listed) == [key for keys in RANKED.values() for key in keys]

    template = seeded["tickets"][0]
    passed = _with_flags(_with_rows(seeded, [
        dict(_row(template, "1", "question", age=10), urgent=True, owner={"who": "driver", "note": "a"}),
        dict(_row(template, "2", "question", age=500), owner={"who": "driver", "note": "b"}),
    ]), [_flag("1", "critical-path-blocker", "gates others")])
    passed["feeder"] = _feeder([_hold("50", "acme/app#1")])
    panel = _drawn(tmp_path, passed)["html"]["in-driver"]
    body = panel.split('<h2 class="in-pass">Passed to the driver by you</h2>', 1)[1]
    assert re.findall(r'data-key="([^"]*)"', body) == ["acme/app#2", "acme/app#1"]

    first, second, young = _repeats(template, 3)
    first["state_age_seconds"] = 5000
    young.update(state_age_seconds=10, urgent=True)
    bulk = _with_rows(seeded, [first, second, young])
    bulk["feeder"] = _feeder([_hold("50", "acme/app#R-3")])
    out = _bulk(tmp_path, bulk, SESSION, [OPEN_BULK, ["settle", None], ["snap", ["in-list", "in-card"]]])
    (opened,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert re.findall(r'data-key="([^"]*)"', opened["in-list"]) == ["acme/app#R-3", "acme/app#R-1", "acme/app#R-2"]
    assert [shown.split(" ")[0] for shown in _ids(opened["in-card"])] == ["app#R-3", "app#R-1", "app#R-2"]


@needs_node
def test_a_poll_that_answers_a_row_drops_it_from_the_list(tmp_path: Path, every_why: dict) -> None:
    answered = copy.deepcopy(every_why)
    answered["tickets"][WHYS.index("question")]["wait"] = None
    answered["generated_at_epoch"] += 2
    out = _script(tmp_path, every_why, ["in-list"], [["poll", answered]])
    key = f'data-key="acme/app#W-{WHYS.index("question") + 1}"'
    assert key in _list(render_pages(every_why)["inbox.html"])
    assert key not in out["html"]["in-list"]
    assert out["html"]["in-list"] == _list(render_pages(answered)["inbox.html"])


@pytest.fixture(scope="module")
def stopped(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    return _with_rows(seeded, [_row(template, str(n), why) for n, why in
                               enumerate(("stuck", "capped", "blocked", "question", "waiting-external"), start=1)]
                      + [_row(template, "6", None)])


def test_the_badge_and_pulse_equal_the_list(stopped: dict) -> None:
    html = render_pages(stopped)["inbox.html"]
    assert len(inbox.waiting_rows(stopped)) == 4
    assert mc_shell.pulse_model(stopped).you == 4
    assert re.search(r'id="mc-inbox-n" aria-hidden="true">4</span>', html)
    assert re.search(r'data-metric="you">you <b>4</b></a>', html)
    assert sum(len(keys) for _, _, keys in _groups(html)) == 4


@needs_node
def test_the_script_badge_and_pulse_equal_the_list(tmp_path: Path, stopped: dict) -> None:
    out = _script(tmp_path, stopped, ["mc-inbox-n", "mc-pulse", "in-list"])
    assert out["text"]["mc-inbox-n"] == "4"
    assert "you 4" in out["text"]["mc-pulse"]
    assert out["html"]["in-list"].count('class="in-row"') == 4


def test_inbox_loads_nothing_external(hostile: dict) -> None:
    for name, text in (("css", inbox.CSS), ("js", read_asset("js/inbox.js"))):
        for banned in ("http", "//", "url(", "@import", "data:"):
            assert banned not in text, (name, banned)
    causes = re.search(r"var IN_CAUSES = (.*?);\n", inbox.SCRIPT).group(1)
    assert "http" not in causes and "//" not in causes
    html = render_pages(hostile)["inbox.html"]
    assert "style=" not in _list(html)
    assert "<img" not in html
    assert re.findall(r"<[^>]*\ssrc=([^\s>]*)", html) == ['"/app.js"']
    assert HOSTILE_REPO not in html and HOSTILE_TITLE not in html
    assert f'data-key="{htmllib.escape(HOSTILE_REPO)}#' in html
    assert htmllib.escape(HOSTILE_TITLE) in html


INBOX_HARNESS = POLL_HARNESS.replace(
    "global.fetch = (url, opts) => {",
    "const apiCalls = [];\n"
    "const posts = [];\n"
    "const held = [];\n"
    "let actInflight = 0;\n"
    "let maxInflight = 0;\n"
    "const isHidden = (node) => { for (let n = node; n; n = n.parentNode) if (n.hidden) return true; return false; };\n"
    "const isDisabled = (node) => !!(node.disabled || node.hasAttribute('disabled'));\n"
    "const ensureUsable = (node, kind, label) => {\n"
    "  if (isDisabled(node)) throw new Error('disabled ' + kind + ': ' + label);\n"
    "  if (isHidden(node)) throw new Error('hidden ' + kind + ': ' + label);\n"
    "};\n"
    "global.fetch = (url, opts) => {\n"
    "  if (String(url).startsWith('/api/')) {\n"
    "    apiCalls.push(url);\n"
    "    if (opts.method === 'POST') posts.push({url, body: JSON.parse(opts.body)});\n"
    "    let answer = (evalsAnswer || {})[url];\n"
    "    if (Array.isArray(answer)) answer = answer.shift();\n"
    "    if (!answer) return Promise.reject(new Error('offline'));\n"
    "    const act = url === '/api/act' || url === '/api/settings';\n"
    "    if (act) { actInflight += 1; maxInflight = Math.max(maxInflight, actInflight); }\n"
    "    const response = {ok: answer.status >= 200 && answer.status < 300, status: answer.status,\n"
    "      json: () => { if (act) actInflight -= 1; return Promise.resolve(answer.body); }};\n"
    "    if (answer.hold) return new Promise(resolve => held.push(() => resolve(response)));\n"
    "    return Promise.resolve(response);\n"
    "  }",
).replace(
    "    } else if (kind === 'press') {\n"
    "      const node = find(body, n => n.attrs[arg[0]] === arg[1]);\n"
    "      if (!node) throw new Error('nothing to press: ' + JSON.stringify(arg));\n"
    "      fire(node, 'click');",
    "    } else if (kind === 'posted') {\n"
    "      steps.push({posted: posts.length});\n"
    "    } else if (kind === 'acted') {\n"
    "      steps.push({acted: posts.filter(p => p.url === '/api/act').length});\n"
    "    } else if (kind === 'card') {\n"
    "      steps.push({card: document.getElementById('in-card').textContent});\n"
    "    } else if (kind === 'settle') {\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'release') {\n"
    "      held.shift()();\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'run') {\n"
    "      const group = find(body, n => n.className === 'in-group' && n.attrs['aria-label'] === arg[0]);\n"
    "      const node = group && find(group, n => n.attrs['data-run'] === arg[1]);\n"
    "      if (!node) throw new Error('no run button: ' + arg);\n"
    "      ensureUsable(node, 'button', arg);\n"
    "      fire(node, 'click');\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'answer') {\n"
    "      Object.assign(evalsAnswer, arg);\n"
    "    } else if (kind === 'button') {\n"
    "      const node = find(body, n => n.tagName === 'button' && n.textContent === arg);\n"
    "      if (!node) throw new Error('no button: ' + arg);\n"
    "      ensureUsable(node, 'button', arg);\n"
    "      fire(node, 'click');\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'focusbutton') {\n"
    "      const node = find(body, n => n.tagName === 'button' && n.textContent === arg);\n"
    "      if (!node) throw new Error('no button: ' + arg);\n"
    "      ensureUsable(node, 'button', arg);\n"
    "      node.focus();\n"
    "    } else if (kind === 'enter') {\n"
    "      const node = document.activeElement;\n"
    "      if (!node) throw new Error('no active element to enter');\n"
    "      ensureUsable(node, 'control', node.textContent);\n"
    "      steps.push({entered: node.textContent});\n"
    "      fire(node, 'click');\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'status') {\n"
    "      status = arg;\n"
    "    } else if (kind === 'force') {\n"
    "      const node = Array.isArray(arg)\n"
    "        ? find(body, n => n.attrs[arg[0]] === arg[1])\n"
    "        : find(body, n => n.tagName === 'button' && n.textContent === arg);\n"
    "      if (!node) throw new Error('no control to force: ' + JSON.stringify(arg));\n"
    "      steps.push({force: arg, disabled: isDisabled(node)});\n"
    "      fire(node, 'click');\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'double') {\n"
    "      const node = find(body, n => n.tagName === 'button' && n.textContent === arg);\n"
    "      if (!node) throw new Error('no button: ' + arg);\n"
    "      ensureUsable(node, 'button', arg);\n"
    "      fire(node, 'click');\n"
    "      fire(node, 'click');\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'value') {\n"
    "      steps.push({value: document.activeElement ? document.activeElement.value : null});\n"
    "    } else if (kind === 'fetches') {\n"
    "      steps.push({fetches});\n"
    "    } else if (kind === 'polls') {\n"
    "      steps.push({polls: pollTimers.size, pollSchedules});\n"
    "    } else if (kind === 'timers') {\n"
    "      for (const [id, timer] of [...timers.entries()]) {\n"
    "        if (!timers.has(id)) continue;\n"
    "        timers.delete(id);\n"
    "        timer.fn();\n"
    "      }\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'tick') {\n"
    "      nowMs += Number(arg) || 0;\n"
    "      while (true) {\n"
    "        let next = null;\n"
    "        for (const [id, timer] of timers.entries()) {\n"
    "          if (timer.at <= nowMs && (!next || timer.at < next[1].at || (timer.at === next[1].at && id < next[0]))) {\n"
    "            next = [id, timer];\n"
    "          }\n"
    "        }\n"
    "        if (!next) break;\n"
    "        timers.delete(next[0]);\n"
    "        next[1].fn();\n"
    "      }\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'delays') {\n"
    "      steps.push({delays: [...timers.values()].map(timer => timer.at - nowMs)});\n"
    "    } else if (kind === 'tiles') {\n"
    "      const tiles = [];\n"
    "      const walk = n => { if (n.tagName === 'button' && n.className.split(' ').includes('in-opt'))\n"
    "        tiles.push({act: n.attrs['data-act'], disabled: !!n.disabled}); n.children.forEach(walk); };\n"
    "      walk(document.getElementById('in-card'));\n"
    "      steps.push({tiles});\n"
    "    } else if (kind === 'press') {\n"
    "      const node = find(body, n => n.attrs[arg[0]] === arg[1]);\n"
    "      if (!node) throw new Error('nothing to press: ' + JSON.stringify(arg));\n"
    "      ensureUsable(node, 'control', JSON.stringify(arg));\n"
    "      fire(node, 'click');",
).replace(
    "      polls.splice(0).forEach(fn => fn());\n",
    "      const due = [...pollTimers.values()];\n"
    "      pollTimers.clear();\n"
    "      due.forEach(fn => fn());\n",
).replace(
    "global.setTimeout = (fn, ms) => { if (ms === 1500) polls.push(fn); return 0; };",
    "const timers = new Map();\n"
    "const pollTimers = new Map();\n"
    "let timerId = 0;\n"
    "let pollSchedules = 0;\n"
    "global.setTimeout = (fn, ms) => {\n"
    "  timerId += 1;\n"
    "  if (ms === 1500) { pollSchedules += 1; pollTimers.set(timerId, fn); }\n"
    "  else timers.set(timerId, {fn, ms, at: nowMs + (Number(ms) || 0)});\n"
    "  return timerId;\n"
    "};\n"
    "global.clearTimeout = (id) => { timers.delete(id); pollTimers.delete(id); };",
).replace(
    "process.stdout.write(JSON.stringify({fetches,",
    "process.stdout.write(JSON.stringify({api: apiCalls, posts, maxInflight, fetches, polls: pollTimers.size, pollSchedules, timers: timers.size, intervals: intervals.length,",
).replace(
    "getElementById: (id) => ids[id] || null,",
    "getElementById: (id) => ids[id] && ids[id].isConnected ? ids[id] : null,",
)
SESSION = {"/api/session": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "c"}}}
SIGNED_OUT = {"/api/session": {"status": 200, "body": {"signed_in": False}}}
ASK_URL = "/api/ask?repo=acme%2Fapp&id=C1"
PICK = ["click", {"attr": {"data-key": "acme/app#W-1"}}]
EMPTY_CARD = '<p class="empty">Pick a row to see exactly what is asked.</p>'
OPENING = "The reviewer blocked F1 again in round 3. Which option settles it?"
COMMENT_URL = "https://github.com/acme/app/pull/7#issuecomment-1"
VERDICT_URL = "https://github.com/acme/app/pull/7#issuecomment-2"


def _waiting(template: dict, why: str, *, comment_id: str | None = "C1", detail: str | None = None,
             actions: tuple[str, ...] = ("close", "hand-off"), ticket_id: str = "W-1") -> dict:
    row = _row(template, ticket_id, why, pr="7", title=f"title {why}", age=4000)
    row["wait"] = {"why": why, "comment_id": comment_id, "detail": detail}
    row["actions"] = list(actions)
    return row


def _ask(parsed: dict, text: str = "", url: str = COMMENT_URL) -> dict:
    return {ASK_URL: {"status": 200, "body": {"id": "C1", "author": "grok-bot", "created_at": "2026-11-30T10:00:00Z",
                                              "url": url, "text": text, "truncated": False, "parsed": parsed}}}


def _stop(*options: tuple[str, str], opening: str = OPENING) -> dict:
    return {"kind": "stop", "opening": opening,
            "quotes": [{"speaker": "The reviewer", "link": VERDICT_URL, "text": "F1 still blocks."}],
            "options": [{"name": name, "consequence": does} for name, does in options]}


def _card(tmp_path: Path, snapshot: dict, api: dict, actions: list | None = None) -> dict:
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                      ["in-list", "in-card", "in-toast"], [["settle", None], PICK, ["settle", None]] + (actions or []),
                      evals=api)
    out["tiles"] = [(htmllib.unescape(name), htmllib.unescape(does)) for name, does in re.findall(
        r'<b class="in-opt-name">([^<]*)</b><span class="in-opt-does">([^<]*)</span>', out["html"]["in-card"])]
    return out


def _sole(seeded: dict, row: dict) -> dict:
    return _with_rows(seeded, [row])


def test_every_action_has_one_option_with_its_label() -> None:
    assert set(inbox.OPTIONS) == set(ACTIONS)
    assert {name: option.label for name, option in inbox.OPTIONS.items()} == {
        name: spec.label for name, spec in ACTIONS.items()} | {"answer": "Custom reply"}
    assert all(option.consequence.endswith(".") for option in inbox.OPTIONS.values())
    assert inbox.OPTION_FOR_WHY[("another-round", "unsat")].label == "Fix round"


def test_the_page_carries_an_empty_card_beside_the_list(every_why: dict) -> None:
    html = render_pages(every_why)["inbox.html"]
    assert ('<section class="in-card" id="in-card" aria-label="The decision">'
            f'{EMPTY_CARD}</section>') in html
    assert html.index('class="in-yours"') < html.index('id="in-list"') < html.index('id="in-card"')


@needs_node
def test_nothing_picked_draws_the_server_card(tmp_path: Path, every_why: dict) -> None:
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(every_why)["app.js"], every_why, "inbox",
                      ["in-list", "in-card"], [["settle", None]], evals=SESSION)
    assert out["html"]["in-card"] == EMPTY_CARD
    assert _unacted(out["html"]["in-list"]) == _list(render_pages(every_why)["inbox.html"])
    assert out["api"] == ["/api/session"]


@needs_node
def test_a_stop_ask_reads_its_opening_and_the_comment_wording_for_its_options(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "repeat-stop",
                                      actions=("another-round", "close", "hand-off")))
    polled = copy.deepcopy(snapshot)
    polled["generated_at_epoch"] += 2
    api = SESSION | _ask(_stop(("another round", "An approver's /go resumes the paused fix."),
                               ("Overrule the finding", "Records the decision."), ("Split", "Closes this PR.")))
    out = _card(tmp_path, snapshot, api, [["poll", polled], ["settle", None]])
    card = out["text"]["in-card"]
    assert OPENING in card
    assert "grok-bot asks" in card
    assert out["tiles"] == [
        ("Another round", "An approver's /go resumes the paused fix."),
        ("Close", inbox.OPTIONS["close"].consequence),
        ("Hand off", inbox.OPTIONS["hand-off"].consequence),
    ]
    assert "Overrule" not in card and "Split" not in card
    assert out["api"].count(ASK_URL) == 1
    assert 'aria-current="true"' in out["html"]["in-list"]
    assert f'href="{COMMENT_URL}"' in out["html"]["in-card"]
    assert f'href="{VERDICT_URL}"' in out["html"]["in-card"]
    assert 'href="https://github.com/acme/app/pull/7"' in out["html"]["in-card"]
    assert 'rel="noopener noreferrer"' in out["html"]["in-card"]


@needs_node
def test_an_unsat_row_offers_a_fix_round_in_the_comment_wording(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "unsat", actions=("another-round", "close")))
    api = SESSION | _ask(_stop(("Change the criterion", "New wording."), ("Fix round", "The builder gets a fix round."),
                               opening="The reviewer called F2 unsatisfiable in round 2. Which option settles it?"))
    out = _card(tmp_path, snapshot, api)
    assert out["tiles"] == [("Fix round", "The builder gets a fix round."),
                            ("Close", inbox.OPTIONS["close"].consequence)]
    assert "Change the criterion" not in out["text"]["in-card"]


@needs_node
def test_an_unsat_row_without_comment_options_reads_the_fix_round_wording(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "unsat", comment_id=None, actions=("another-round",)))
    out = _card(tmp_path, snapshot, SESSION)
    fix = inbox.OPTION_FOR_WHY[("another-round", "unsat")]
    assert out["tiles"] == [(fix.label, fix.consequence)]


@needs_node
@pytest.mark.parametrize("why", ["repeat-stop", "capped"])
def test_repeat_and_capped_stops_list_another_round_overrule_and_split_in_order(
    tmp_path: Path, seeded: dict, why: str
) -> None:
    names = applicable(Wait(why), hand_off=True)
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], why, comment_id=None, actions=tuple(names)))
    out = _card(tmp_path, snapshot, SESSION)
    stop = {option.name: option.consequence for option in STOP_OPTIONS["repeat" if why == "repeat-stop" else "capped"]}
    assert out["tiles"] == [
        ("Another round", inbox.OPTIONS["another-round"].consequence),
        ("Overrule the finding", stop["Overrule the finding"]),
        ("Split", stop["Split"]),
        ("Close", inbox.OPTIONS["close"].consequence),
        ("Hand off", inbox.OPTIONS["hand-off"].consequence),
    ]


@needs_node
def test_an_unsat_stop_lists_change_the_criterion_fix_round_and_split_without_overrule(
    tmp_path: Path, seeded: dict
) -> None:
    names = applicable(Wait("unsat"), hand_off=True)
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "unsat", comment_id=None, actions=tuple(names)))
    out = _card(tmp_path, snapshot, SESSION)
    stop = {option.name: option.consequence for option in STOP_OPTIONS["unsat"]}
    assert out["tiles"] == [
        ("Change the criterion", stop["Change the criterion"]),
        ("Fix round", inbox.OPTION_FOR_WHY[("another-round", "unsat")].consequence),
        ("Split", stop["Split"]),
        ("Close", inbox.OPTIONS["close"].consequence),
        ("Hand off", inbox.OPTIONS["hand-off"].consequence),
    ]
    assert "Overrule" not in out["text"]["in-card"]


@needs_node
@pytest.mark.parametrize(("why", "first"), [
    ("repeat-stop", "Another round"),
    ("capped", "Another round"),
    ("unsat", "Fix round"),
])
def test_a_running_stop_omits_overrule_split_and_hand_off(
    tmp_path: Path, seeded: dict, why: str, first: str
) -> None:
    names = applicable(Wait(why), hand_off=False, running=True)
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], why, comment_id=None, actions=tuple(names)))
    out = _card(tmp_path, snapshot, SESSION)
    assert [name for name, _ in out["tiles"]] == [first, "Close"]
    assert "Overrule" not in out["text"]["in-card"]
    assert "Split" not in out["text"]["in-card"]


@needs_node
def test_a_question_handoff_lists_each_question_its_choices_and_default(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    parsed = {"kind": "questions", "questions": [
        {"text": "Which store?", "options": ["sqlite", "postgres"], "default": "sqlite", "tag": "product"},
        {"text": "Ship behind a flag?", "options": [], "default": None, "tag": None},
    ]}
    out = _card(tmp_path, snapshot, SESSION | _ask(parsed))
    card = out["text"]["in-card"]
    for shown in ("Which store?", "sqlite", "postgres", "Default: sqlite", "Ship behind a flag?"):
        assert shown in card, shown
    assert card.count("Default:") == 1
    assert out["tiles"][0] == ("Custom reply", inbox.OPTIONS["answer"].consequence)


@needs_node
def test_another_comment_reads_its_first_line_after_the_header(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", detail="the detail", actions=("retry", "close")))
    text = "<!-- orch:v1 kind=stuck from=grok-bot -->\n\n  The build step failed twice.  \nMore below."
    out = _card(tmp_path, snapshot, SESSION | _ask({}, text))
    card = out["text"]["in-card"]
    assert "The build step failed twice." in card
    assert "More below." not in card and "orch:v1" not in card and "the detail" not in card


@needs_node
@pytest.mark.parametrize("detail", ["Requeue the failed review step.", None])
def test_a_row_with_no_comment_reads_its_detail_and_links_the_ticket(tmp_path: Path, seeded: dict,
                                                                     detail: str | None) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, detail=detail,
                                      actions=("retry", "close")))
    out = _card(tmp_path, snapshot, SESSION)
    card = out["text"]["in-card"]
    assert (detail or "Stopped, needs a call") in card
    assert 'href="ticket.html#t=acme%2Fapp%23W-1"' in out["html"]["in-card"]
    assert "full story" in card
    assert "/api/ask" not in " ".join(out["api"])
    assert "error" not in card.lower()
    assert out["tiles"] == [("Requeue", inbox.OPTIONS["retry"].consequence),
                            ("Close", inbox.OPTIONS["close"].consequence)]


@needs_node
def test_a_linear_question_reads_no_ask_from_github(tmp_path: Path, seeded: dict) -> None:
    linear_id = "3f1c2a9e-8b7d-4c6e-9a51-0d2e4f6b8c13"
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", comment_id=linear_id,
                                      detail="the detail", actions=("answer", "close")))
    linear_ask = f"/api/ask?repo=acme%2Fapp&id={linear_id}"
    out = _card(tmp_path, snapshot, SESSION | {linear_ask: {"status": 400, "body": {"error": "bad-id"}}})
    card = out["text"]["in-card"]
    assert "the detail" in card
    assert not any(call.startswith("/api/ask") for call in out["api"])
    for failure in ("Reading the ask", "did not return", "did not answer", "cannot read"):
        assert failure not in card, failure


@needs_node
@pytest.mark.parametrize(("status", "body", "sentence"), [
    (404, {"error": "not-in-snapshot"}, "The snapshot no longer names this comment; the next poll will catch up."),
    (429, {"error": "rate-limited", "retry_after": 12}, "GitHub is rate-limiting reads; retry in 12 s."),
    (502, {"error": "github"}, "GitHub did not return the comment."),
    (None, None, "The dashboard did not answer."),
])
def test_a_failed_read_falls_back_to_the_detail_in_words(tmp_path: Path, seeded: dict, status: int | None,
                                                         body: dict | None, sentence: str) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", detail="the detail", actions=("retry",)))
    api = SESSION | ({ASK_URL: {"status": status, "body": body}} if status else {})
    polled = copy.deepcopy(snapshot)
    polled["generated_at_epoch"] += 2
    out = _card(tmp_path, snapshot, api, [["poll", polled], ["settle", None]])
    card = out["text"]["in-card"]
    assert "the detail" in card and sentence in card
    for code in ("not-in-snapshot", "rate-limited", "no-session", "error", "network"):
        assert code not in card, code
    assert not re.search(r"\bgithub\b", card)
    assert out["api"].count(ASK_URL) == 1


@needs_node
@pytest.mark.parametrize(("status", "body"), [
    (401, {"error": "no-session"}),
    (403, {"error": "csrf"}),
    (502, {"error": "github", "github_status": 401}),
])
def test_an_ended_sign_in_offers_the_sign_in_and_reads_the_ask_once_back(tmp_path: Path, seeded: dict,
                                                                          status: int, body: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", detail="the detail", actions=("retry",)))
    back = _ask(_stop(("Requeue", "Requeued as the comment says.")))
    back["/api/signin"] = {"status": 200, "body": {"user_code": "AB-12", "verification_uri": "https://github.com/login/device",
                                                   "interval": 5}}
    back["/api/signin/poll"] = {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "c2"}}
    out = _card(tmp_path, snapshot, SESSION | {ASK_URL: {"status": status, "body": body}},
                [["answer", back], ["button", "Sign in with GitHub"], ["timers", None],
                 ["settle", None]])
    card = out["text"]["in-card"]
    assert OPENING in card and "the detail" not in card
    assert ("Requeue", "Requeued as the comment says.") in out["tiles"]
    assert out["api"].count(ASK_URL) == 2


@needs_node
def test_a_reader_who_is_not_the_approver_is_told_so_and_can_sign_out(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", detail="the detail", actions=("retry",)))
    out = _card(tmp_path, snapshot, SESSION | {ASK_URL: {"status": 403, "body": {"error": "not-approver"}}})
    card = out["text"]["in-card"]
    assert "the detail" in card
    assert "max is signed in, but only the factory's approver can read the ask here." in card
    assert "sign-in has ended" not in card
    assert '<button type="button">Sign out</button>' in out["html"]["in-card"]


def test_every_inbox_container_spans_the_main_grid(every_why: dict) -> None:
    from lib.dashboard_page import app_css
    html = render_pages(every_why)["inbox.html"]
    inner = html[html.index('<main id="hud" tabindex="-1">') + len('<main id="hud" tabindex="-1">'):html.index("</main>")]
    depth, tops = 0, []
    for closing, tag, attrs in re.findall(r"<(/?)([a-z0-9]+)([^>]*)>", inner):
        if closing:
            depth -= 1
            continue
        if depth == 0:
            tops.append(re.search(r'class="([^"]*)"', attrs).group(1).split()[0])
        depth += 1
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", app_css())
    def spans(cls: str) -> bool:
        decls = [body for sel, body in rules if f".{cls}" in [s.strip() for s in sel.split(",")]]
        return any("grid-column:1/-1" in d or "position:absolute" in d or "position:fixed" in d for d in decls)
    assert tops == ["in-top", "in-owners", "in-yours", "in-driver", "in-toast"]
    assert [cls for cls in tops if not spans(cls)] == []


@needs_node
def test_a_failed_read_is_tried_again_after_a_minute(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", detail="the detail", actions=("retry",)))
    polled = copy.deepcopy(snapshot)
    polled["generated_at_epoch"] += 61
    api = SESSION | {ASK_URL: {"status": 502, "body": {"error": "github"}}}
    out = _card(tmp_path, snapshot, api, [["advance", 61], ["poll", polled], ["settle", None]])
    assert out["api"].count(ASK_URL) == 2


@needs_node
@pytest.mark.parametrize(("session", "note"), [
    (SIGNED_OUT, "Sign in with GitHub to read the ask word for word."),
    ({}, "The ask is a comment on GitHub that this dashboard cannot read."),
])
def test_signed_out_reads_the_detail_and_offers_the_sign_in(tmp_path: Path, seeded: dict, session: dict,
                                                            note: str) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", detail="the detail", actions=("retry",)))
    out = _card(tmp_path, snapshot, session | _ask(_stop(("Requeue", "x"))))
    card = out["text"]["in-card"]
    assert "the detail" in card and note in card
    assert ("Sign in with GitHub" in card.replace(note, "")) == (session == SIGNED_OUT)
    assert ASK_URL not in out["api"]


@needs_node
def test_a_hostile_comment_is_shown_as_text(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "repeat-stop", actions=("another-round",)))
    out = _card(tmp_path, snapshot, SESSION | _ask(_stop(("Another round", HOSTILE_TITLE), opening=HOSTILE_TITLE),
                                                    url="javascript:alert(1)"))
    html = out["html"]["in-card"]
    assert HOSTILE_TITLE in out["text"]["in-card"]
    assert "<img" not in html and htmllib.escape(HOSTILE_TITLE) in html
    assert "javascript:" not in html


@needs_node
def test_a_poll_that_answers_the_picked_row_empties_the_card(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    snapshot = _with_rows(seeded, [_waiting(template, "stuck", comment_id=None, detail="d", actions=("retry",)),
                                   _waiting(template, "question", comment_id=None, ticket_id="W-2")])
    answered = copy.deepcopy(snapshot)
    answered["tickets"][0]["wait"] = None
    answered["generated_at_epoch"] += 2
    out = _card(tmp_path, snapshot, SESSION, [["poll", answered]])
    assert out["html"]["in-card"] == EMPTY_CARD
    assert _unacted(out["html"]["in-list"]) == _list(render_pages(answered)["inbox.html"])


@needs_node
def test_enter_on_a_focused_row_picks_it(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, detail="d", actions=("retry",)))
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                      ["in-list", "in-card"], [["settle", None], ["focus", ["data-key", "acme/app#W-1"]],
                                               ["keyon", "Enter"]], evals=SESSION)
    assert out["steps"] == [{"keyon": "Enter", "prevented": True}]
    assert "Requeue" in out["text"]["in-card"]


ACT_URL = "/api/act"
NOTE_BAR = ["data-note", "bar"]
HEAD_URL = "/api/head"
HEAD = "a" * 40
HEAD_OK = {HEAD_URL: {"status": 200, "body": {"head": HEAD}}}
POSTED = "Posted. The factory acts on its next poll, usually within 4 minutes."
ANSWER_LABEL = "Your answer, in your words. It is posted on the PR for the builder."
CRITERION_LABEL = "The new wording of the criterion. The reviewer checks this head against it at the same round."
QUESTION = {"kind": "questions", "questions": [{"text": "Which store?", "options": [], "default": None, "tag": None}]}


def _acts(html: str) -> list[tuple[str, str]]:
    return [(name, htmllib.unescape(label)) for name, label in re.findall(
        r'<button class="in-opt" type="button" data-act="([^"]*)"[^>]*><b class="in-opt-name">([^<]*)</b>', html)]


def _send(tmp_path: Path, snapshot: dict, api: dict, action: str, words: str, after: list | None = None) -> dict:
    return _card(tmp_path, snapshot, api, [["focus", NOTE_BAR], ["type", words], ["press", ["data-act", action]],
                                           ["settle", None], *(after or []), ["button", "Send now"], ["settle", None],
                                           ["timers", None]])


def _now(tmp_path: Path, snapshot: dict, api: dict, action: str, after: list | None = None) -> dict:
    return _card(tmp_path, snapshot, api, [["press", ["data-act", action]], ["settle", None], ["button", "Send now"],
                                           ["settle", None], *(after or [])])


def _toast(out: dict) -> str:
    assert out["hidden"]["in-toast"] is False
    return out["text"]["in-toast"]


def _bumped(snapshot: dict) -> dict:
    fresh = copy.deepcopy(snapshot)
    fresh["generated_at_epoch"] += 2
    return fresh


@needs_node
@pytest.mark.parametrize(("why", "hand_off"), [(why, True) for why in HEADING] + [("stuck", False)])
def test_the_buttons_are_exactly_the_rows_actions(tmp_path: Path, seeded: dict, why: str, hand_off: bool) -> None:
    names = applicable(Wait(why), hand_off=hand_off)
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], why, comment_id=None, actions=tuple(names)))
    out = _card(tmp_path, snapshot, SESSION | HEAD_OK)
    labels = {name: (inbox.OPTION_FOR_WHY.get((name, why)) or inbox.OPTIONS[name]).label for name in names}
    assert _acts(out["html"]["in-card"]) == [(name, labels[name]) for name in names]
    assert ("hand-off" in dict(_acts(out["html"]["in-card"]))) == hand_off


@needs_node
def test_signed_out_draws_the_options_without_buttons(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    out = _card(tmp_path, snapshot, SIGNED_OUT)
    assert _acts(out["html"]["in-card"]) == []
    assert [name for name, _ in out["tiles"]] == ["Requeue", "Close"]
    assert "Let the driver decide" not in out["html"]["in-card"]


@needs_node
def test_send_posts_the_act_body_and_shows_posted(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(QUESTION) | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _send(tmp_path, snapshot, api, "answer", "Use sqlite.")
    assert [post for post in out["posts"] if post["url"] == ACT_URL] == [{"url": ACT_URL, "body": {
        "repo": "acme/app", "ticket_id": "W-1", "action": "answer", "expect_state": "waiting-max",
        "expect_why": "question", "expect_comment_id": "C1", "words": "Use sqlite."}}]
    assert POSTED in _toast(out)
    assert f'href="{COMMENT_URL}"' in out["html"]["in-toast"]


@needs_node
def test_close_sends_no_comment_id(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    out = _now(tmp_path, snapshot, SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}, "close")
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"] == {"repo": "acme/app", "ticket_id": "W-1", "action": "close", "expect_state": "waiting-max",
                            "expect_why": "stuck"}
    assert POSTED in _toast(out)
    assert f'href="{COMMENT_URL}"' in out["html"]["in-toast"]
    assert "<textarea" not in out["html"]["in-card"]


CLOSE_HELD = [["press", ["data-act", "close"]], ["settle", None]]
SELF_CONTAINED = [name for name, spec in ACTIONS.items() if not spec.needs_words]


def _self_contained_why(action: str) -> str:
    if action in ("ok", "rerun-qa"):
        return "visual-qa-review"
    return next(why for why in HEADING if why in ACTIONS[action].applies)


def _snap_steps(out: dict) -> list[dict]:
    return [step for step in out["steps"] if "snap" in step]


def _snaps(out: dict) -> list[dict]:
    return [step["snap"] for step in _snap_steps(out)]


def test_self_contained_actions_match_the_twelve_words_free_options() -> None:
    assert SELF_CONTAINED == [
        "ok", "rerun-qa", "approve-plan", "split", "another-round",
        "overrule", "split-stop", "retry", "resume", "waive-qa", "close", "hand-off",
    ]


@needs_node
@pytest.mark.parametrize("action", SELF_CONTAINED)
def test_a_self_contained_option_holds_its_act_behind_undo_for_five_seconds(
    tmp_path: Path, seeded: dict, action: str
) -> None:
    why = _self_contained_why(action)
    actions = tuple(applicable(Wait(why), hand_off=True))
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], why, comment_id=None, actions=actions))
    api = SESSION | HEAD_OK | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [
        ["press", ["data-act", action]], ["settle", None], ["snap", ["in-card", "in-toast"]],
        ["delays", None], ["acted", None],
        ["tick", 3000], ["acted", None],
        ["poll", _bumped(snapshot)], ["settle", None], ["snap", ["in-toast"]],
        ["delays", None], ["acted", None],
        ["tick", 1999], ["delays", None], ["acted", None],
        ["tick", 1], ["delays", None], ["acted", None],
    ])
    held, after_poll = _snap_steps(out)
    label = (inbox.OPTION_FOR_WHY.get((action, why)) or inbox.OPTIONS[action]).label
    assert [step["hidden"]["in-toast"] for step in (held, after_poll)] == [False, False]
    assert "<textarea" not in held["snap"]["in-card"] and 'aria-expanded="true"' not in held["snap"]["in-card"]
    assert ">Undo</button>" in held["snap"]["in-toast"] and ">Send now</button>" in held["snap"]["in-toast"]
    assert label in held["snap"]["in-toast"] and "app#W-1" in held["snap"]["in-toast"]
    assert after_poll["snap"]["in-toast"] == held["snap"]["in-toast"]
    assert [step["delays"] for step in out["steps"] if "delays" in step] == [[5000], [2000], [1], []]
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 0, 0, 0, 1]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    expected = {
        "repo": "acme/app", "ticket_id": "W-1", "action": action,
        "expect_state": "waiting-max", "expect_why": why,
        **({"head": HEAD} if ACTIONS[action].head_bound else {}),
    }
    assert post["body"] == expected
    assert POSTED in _toast(out)


@needs_node
def test_undo_posts_nothing_and_hides_the_toast(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [
        *CLOSE_HELD, ["snap", ["in-toast"]], ["delays", None],
        ["tick", 2000], ["delays", None],
        ["button", "Undo"], ["delays", None],
        ["tick", 3000], ["timers", None],
    ])
    (held,) = _snap_steps(out)
    assert held["hidden"]["in-toast"] is False
    assert ">Undo</button>" in held["snap"]["in-toast"] and ">Send now</button>" in held["snap"]["in-toast"]
    assert [step["delays"] for step in out["steps"] if "delays" in step] == [[5000], [3000], []]
    assert out["posts"] == []
    assert out["hidden"]["in-toast"] is True and out["html"]["in-toast"] == ""


@needs_node
def test_send_now_posts_immediately_once_with_its_comment_link(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [
        *CLOSE_HELD, ["acted", None], ["delays", None],
        ["tick", 2000], ["acted", None], ["delays", None],
        ["button", "Send now"], ["settle", None],
        ["acted", None], ["delays", None],
        ["tick", 3000], ["timers", None], ["acted", None],
    ])
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 0, 1, 1]
    assert [step["delays"] for step in out["steps"] if "delays" in step] == [[5000], [3000], []]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["action"] == "close"
    assert "words" not in post["body"]
    assert POSTED in _toast(out)
    assert f'href="{COMMENT_URL}"' in out["html"]["in-toast"]


@needs_node
def test_dismiss_hides_a_refusal_in_the_toast(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: {"status": 409, "body": {"error": "not-applicable"}}}
    out = _now(tmp_path, snapshot, api, "close", [["snap", ["in-toast"]], ["button", "Dismiss"]])
    (refused,) = _snaps(out)
    assert "Nothing was posted." in refused["in-toast"]
    assert out["hidden"]["in-toast"] is True and out["html"]["in-toast"] == ""


@needs_node
def test_queuing_another_act_sends_the_held_one_first_and_holds_the_new_one(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [
        ["press", ["data-act", "retry"]], ["settle", None], ["acted", None], ["delays", None],
        ["tick", 2000], ["acted", None],
        *CLOSE_HELD, ["acted", None], ["delays", None], ["snap", ["in-toast"]],
        ["tick", 2000],
        *CLOSE_HELD, ["acted", None], ["delays", None], ["snap", ["in-toast"]],
        ["button", "Send now"], ["settle", None], ["acted", None], ["delays", None], ["timers", None], ["acted", None]])
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 0, 1, 1, 2, 2]
    assert [step["delays"] for step in out["steps"] if "delays" in step] == [[5000], [5000], [3000], []]
    first_close, dup_close = _snap_steps(out)
    for step in (first_close, dup_close):
        assert step["hidden"]["in-toast"] is False
        assert "Close" in step["snap"]["in-toast"]
        assert ">Undo</button>" in step["snap"]["in-toast"] and ">Send now</button>" in step["snap"]["in-toast"]
    assert dup_close["snap"]["in-toast"] == first_close["snap"]["in-toast"]
    acts = [post["body"] for post in out["posts"] if post["url"] == ACT_URL]
    assert [body["action"] for body in acts] == ["retry", "close"]
    assert all("words" not in body for body in acts)
    assert POSTED in _toast(out)


HELD_POSTED = {"status": 201, "body": {"url": COMMENT_URL}, "hold": True}
RETRY_HELD = [["press", ["data-act", "retry"]], ["settle", None]]


@needs_node
@pytest.mark.parametrize("path", ["send-now", "flushed"])
def test_a_repeat_click_while_its_act_is_in_flight_posts_once(tmp_path: Path, seeded: dict, path: str) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: [HELD_POSTED, {"status": 201, "body": {"url": COMMENT_URL}}]}
    sent = [["button", "Send now"], ["settle", None]] if path == "send-now" else [*RETRY_HELD]
    out = _card(tmp_path, snapshot, api, [
        *CLOSE_HELD, *sent, ["tiles", None], ["force", ["data-act", "close"]], ["settle", None], ["timers", None],
        ["release", None], ["timers", None], ["settle", None]])
    acts = [post["body"]["action"] for post in out["posts"] if post["url"] == ACT_URL]
    assert acts.count("close") == 1
    assert out["maxInflight"] == (1 if path == "send-now" else 2)
    (tiles,) = [step["tiles"] for step in out["steps"] if "tiles" in step]
    assert {"act": "close", "disabled": True} in tiles
    assert {"force": ["data-act", "close"], "disabled": True} in out["steps"]


@needs_node
@pytest.mark.parametrize("undo", [True, False])
def test_an_earlier_acts_refusal_shows_after_a_later_hold(tmp_path: Path, seeded: dict, undo: bool) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: {"status": 403, "body": {"error": "not-approver"}, "hold": True}}
    out = _card(tmp_path, snapshot, api, [
        *RETRY_HELD, *CLOSE_HELD, *([["button", "Undo"]] if undo else []), ["release", None], ["settle", None]])
    assert [post["body"]["action"] for post in out["posts"] if post["url"] == ACT_URL] == ["retry"]
    toast = _toast(out)
    assert "Requeue on app#W-1 (PR #7). Only the factory's approver can act from the dashboard. Nothing was posted." in toast
    assert (">Undo</button>" in out["html"]["in-toast"]) is not undo


@needs_node
@pytest.mark.parametrize("reply", [HELD_POSTED, {"status": 403, "body": {"error": "not-approver"}, "hold": True}])
def test_a_focused_undo_survives_an_earlier_acts_reply(tmp_path: Path, seeded: dict, reply: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    out = _card(tmp_path, snapshot, SESSION | {ACT_URL: reply}, [
        *RETRY_HELD, *CLOSE_HELD, ["focusbutton", "Undo"], ["poll", _bumped(snapshot)], ["release", None],
        ["enter", None], ["timers", None], ["settle", None]])
    assert {"entered": "Undo"} in out["steps"]
    assert [post["body"]["action"] for post in out["posts"] if post["url"] == ACT_URL] == ["retry"]
    assert ">Undo</button>" not in out["html"]["in-toast"]


@needs_node
def test_an_earlier_acts_moved_head_shows_after_a_later_hold_is_undone(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok", "close")))
    moved = "b" * 40
    api = SESSION | HEAD_OK | {ACT_URL: [{"status": 409, "body": {"error": "head-changed", "head": moved}, "hold": True},
                                         {"status": 201, "body": {"url": COMMENT_URL}}]}
    out = _card(tmp_path, snapshot, api, [
        ["press", ["data-act", "ok"]], ["settle", None], *CLOSE_HELD, ["button", "Undo"], ["release", None],
        ["settle", None], ["snap", ["in-toast"]], ["press", ["data-act", "ok"]], ["settle", None],
        ["button", "Send now"], ["settle", None]])
    (shown,) = _snaps(out)
    assert "The PR head moved to bbbbbbb. Check it, then send again to act on the new head." in shown["in-toast"]
    assert [post["body"].get("head") for post in out["posts"] if post["url"] == ACT_URL] == [HEAD, moved]


@needs_node
@pytest.mark.parametrize(("why", "comment_id", "action", "sent_id"), [
    ("question", "3f1c2a9e-8b7d-4c6e-9a51-0d2e4f6b8c13", "answer", True),
    ("stuck", None, "close", False),
])
def test_a_spooled_pre_pr_linear_act_shows_posted_without_a_comment_link(
        tmp_path: Path, seeded: dict, why: str, comment_id: str | None, action: str, sent_id: bool) -> None:
    row = _waiting(seeded["tickets"][0], why, comment_id=comment_id, actions=("answer", "close"))
    row.update(pr=None, tracker="linear")
    api = SESSION | {ACT_URL: {"status": 202, "body": {"id": "r-1"}}}
    out = _send(tmp_path, _sole(seeded, row), api, action, "Ship it.") if sent_id else _now(
        tmp_path, _sole(seeded, row), api, action)
    shown, html = _toast(out), out["html"]["in-toast"]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"] == {"repo": "acme/app", "ticket_id": "W-1", "action": action, "expect_state": "waiting-max",
                            "expect_why": why,
                            **({"words": "Ship it.", "expect_comment_id": comment_id} if sent_id else {})}
    assert POSTED in shown
    assert "href=" not in html.split(POSTED, 1)[1]
    assert "the comment" not in shown


@needs_node
def test_picking_a_head_bound_row_reads_the_head_once(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok", "close")))
    api = SESSION | HEAD_OK | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [["posted", None], ["press", ["data-act", "ok"]], ["settle", None],
                                          ["poll", _bumped(snapshot)], ["settle", None], PICK, ["settle", None],
                                          ["button", "Send now"], ["settle", None]])
    assert [step["posted"] for step in out["steps"] if "posted" in step] == [1]
    assert [post["body"] for post in out["posts"] if post["url"] == HEAD_URL] == [{"repo": "acme/app", "pr": 7}]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["head"] == HEAD
    assert "words" not in post["body"]
    assert POSTED in _toast(out)

    visual = _sole(seeded, _waiting(seeded["tickets"][0], "visual-qa-review", comment_id=None,
                                    actions=("ok", "request-changes", "rerun-qa")))
    out = _card(tmp_path / "visual", visual, SESSION | HEAD_OK, [
        ["posted", None], ["press", ["data-act", "ok"]], ["settle", None],
        ["press", ["data-act", "request-changes"]], ["settle", None],
        ["press", ["data-act", "rerun-qa"]], ["settle", None]])
    assert [step["posted"] for step in out["steps"] if "posted" in step] == [1]
    assert [post["body"] for post in out["posts"] if post["url"] == HEAD_URL] == [{"repo": "acme/app", "pr": 7}]


@needs_node
def test_a_new_wait_reads_its_own_head_and_keeps_the_previous_waits_head(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok",)))
    same = _bumped(snapshot)
    second = _bumped(same)
    second["tickets"][0]["wait"]["detail"] = "A second wait."
    back = _bumped(second)
    back["tickets"][0]["wait"] = snapshot["tickets"][0]["wait"]
    moved = "b" * 40
    api = SESSION | {HEAD_URL: [{**HEAD_OK[HEAD_URL], "hold": True}, {"status": 200, "body": {"head": moved}}],
                     ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    ok = ["press", ["data-act", "ok"]]
    out = _card(tmp_path, snapshot, api, [
        ["posted", None], ["poll", same], ["settle", None], PICK, ["settle", None], ["posted", None],
        ["tiles", None], ["force", ["data-act", "ok"]], ["settle", None], ["snap", ["in-card"]], ["poll", second],
        ["settle", None], ok, ["release", None], ["timers", None], ["poll", back], ["settle", None], ok,
        ["timers", None]])
    assert [step["posted"] for step in out["steps"] if "posted" in step] == [1, 1]
    assert {"tiles": [{"act": "ok", "disabled": True}]} in out["steps"]
    assert {"force": ["data-act", "ok"], "disabled": True} in out["steps"]
    (snap,) = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert "<textarea" not in snap and ">Send</button>" not in snap
    assert [post["body"] for post in out["posts"] if post["url"] == HEAD_URL] == [{"repo": "acme/app", "pr": 7}] * 2
    assert [post["body"]["head"] for post in out["posts"] if post["url"] == ACT_URL] == [moved, HEAD]


@needs_node
def test_a_failed_head_read_is_on_the_card_and_retries_on_the_next_pick(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok", "close")))
    api = SESSION | {HEAD_URL: [{"status": 502, "body": {"error": "github"}}, HEAD_OK[HEAD_URL]]}
    sentence = "The dashboard could not read the PR head. Pick this row again to retry."
    out = _card(tmp_path, snapshot, api, [["card", None], ["posted", None], ["poll", _bumped(snapshot)],
                                         ["settle", None], ["card", None], ["posted", None], PICK, ["settle", None]])
    cards = [step["card"] for step in out["steps"] if "card" in step]
    assert len(cards) == 2 and all(sentence in card for card in cards)
    assert [step["posted"] for step in out["steps"] if "posted" in step] == [1, 1]
    assert [post["body"] for post in out["posts"] if post["url"] == HEAD_URL] == [{"repo": "acme/app", "pr": 7}] * 2
    assert sentence not in out["text"]["in-card"]


@needs_node
def test_a_row_with_no_pr_names_that_and_does_not_post(tmp_path: Path, seeded: dict) -> None:
    row = _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok", "close"))
    row["pr"] = None
    snapshot = _sole(seeded, row)
    sentence = "This ticket has no PR, so there is no head to act on."
    out = _card(tmp_path, snapshot, SESSION, [
        ["card", None], ["tiles", None], ["force", ["data-act", "ok"]], ["settle", None], ["snap", ["in-card"]], PICK,
        ["settle", None]])
    (card,) = [step["card"] for step in out["steps"] if "card" in step]
    assert sentence in card
    assert {"tiles": [{"act": "ok", "disabled": True}, {"act": "close", "disabled": False}]} in out["steps"]
    assert {"force": ["data-act", "ok"], "disabled": True} in out["steps"]
    (snap,) = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert "<textarea" not in snap
    assert sentence in out["text"]["in-card"]
    assert out["posts"] == []


@needs_node
def test_a_head_bound_tile_follows_the_linked_pr_within_one_wait(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok", "close")))
    unlinked = _bumped(snapshot)
    unlinked["tickets"][0]["pr"] = None
    relinked = _bumped(unlinked)
    relinked["tickets"][0]["pr"] = "8"
    sentence = "This ticket has no PR, so there is no head to act on."
    out = _card(tmp_path, snapshot, SESSION | HEAD_OK, [
        ["press", ["data-act", "ok"]], ["settle", None], ["delays", None], ["poll", unlinked], ["settle", None],
        ["delays", None], ["tiles", None], ["snap", ["in-card"]], ["poll", relinked], ["settle", None], ["tiles", None],
        ["snap", ["in-card"]]])
    assert [step["delays"] for step in out["steps"] if "delays" in step] == [[5000], []]
    assert out["hidden"]["in-toast"] is True
    assert ACT_URL not in out["api"]
    unlinked_tiles, relinked_tiles = [step["tiles"] for step in out["steps"] if "tiles" in step]
    unlinked_card, relinked_card = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert unlinked_tiles == [{"act": "ok", "disabled": True}, {"act": "close", "disabled": False}]
    assert "<textarea" not in unlinked_card and sentence in unlinked_card
    assert relinked_tiles == [{"act": "ok", "disabled": False}, {"act": "close", "disabled": False}]
    assert sentence not in relinked_card
    assert [post["body"] for post in out["posts"] if post["url"] == HEAD_URL] == [
        {"repo": "acme/app", "pr": 7}, {"repo": "acme/app", "pr": 8}]


@needs_node
def test_request_changes_after_a_return_to_a_cached_pr_sends_the_read_head(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "visual-qa-review", comment_id=None,
                                      actions=("request-changes", "close")))
    relinked = _bumped(snapshot)
    relinked["tickets"][0]["pr"] = "8"
    back = _bumped(relinked)
    back["tickets"][0]["pr"] = "7"
    other = "b" * 40
    api = SESSION | {HEAD_URL: [HEAD_OK[HEAD_URL], {"status": 200, "body": {"head": other}}],
                     ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    edit = ["press", ["data-act", "request-changes"]]
    returned = [["settle", None], ["poll", relinked], ["settle", None], edit, ["settle", None], ["poll", back],
                ["settle", None]]
    out = _card(tmp_path, snapshot, api, [*returned, ["tiles", None]])
    assert {"tiles": [{"act": "request-changes", "disabled": False}, {"act": "close", "disabled": False}]} in out["steps"]
    assert [post["body"]["pr"] for post in out["posts"] if post["url"] == HEAD_URL] == [7, 8]
    out = _card(tmp_path / "send", snapshot, api, [*returned, ["focus", NOTE_BAR], ["type", "Fix the gap."], edit,
                                                   ["settle", None], ["button", "Send now"], ["settle", None]])
    assert [post["body"]["head"] for post in out["posts"] if post["url"] == ACT_URL] == [HEAD]


HEAD_BOUND = ("ok", "request-changes", "rerun-qa")
HEAD_CASES = {
    "reading": {HEAD_URL: {**HEAD_OK[HEAD_URL], "hold": True}},
    "failed": {HEAD_URL: {"status": 502, "body": {"error": "github"}}},
    "no-pr": {},
}


@needs_node
@pytest.mark.parametrize("case", list(HEAD_CASES))
def test_a_head_bound_tile_is_disabled_until_its_head_is_read(tmp_path: Path, seeded: dict, case: str) -> None:
    row = _waiting(seeded["tickets"][0], "visual-qa-review", comment_id=None, actions=(*HEAD_BOUND, "close"))
    if case == "no-pr":
        row["pr"] = None
    presses = [step for name in HEAD_BOUND
               for step in (["force", ["data-act", name]], ["settle", None], ["snap", ["in-card", "in-toast"]])]
    released = [["release", None], ["tiles", None]] if case == "reading" else []
    out = _card(tmp_path, _sole(seeded, row), SESSION | HEAD_CASES[case], [
        ["tiles", None], *presses, ["press", ["data-act", "close"]], ["settle", None], ["snap", ["in-card", "in-toast"]],
        *released])
    tiles = [step["tiles"] for step in out["steps"] if "tiles" in step]
    assert tiles[0] == [{"act": name, "disabled": True} for name in HEAD_BOUND] + [{"act": "close", "disabled": False}]
    *locked, opened = _snaps(out)
    assert len(locked) == len(HEAD_BOUND)
    for snap in locked:
        assert "<textarea" not in snap["in-card"] and ">Send</button>" not in snap["in-card"]
        assert ">Undo</button>" not in snap["in-toast"]
    assert "<textarea" not in opened["in-card"]
    assert ">Undo</button>" in opened["in-toast"] and ">Send now</button>" in opened["in-toast"]
    assert [post for post in out["posts"] if post["url"] == ACT_URL] == []
    if case == "reading":
        assert tiles[1] == [{"act": name, "disabled": False} for name in (*HEAD_BOUND, "close")]


def test_a_disabled_tile_reads_as_disabled() -> None:
    assert "button.in-opt:disabled{" in inbox.CSS
    assert "button.in-opt:hover:not(:disabled){" in inbox.CSS


@needs_node
def test_the_harness_clears_a_cleared_timer(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    out = _card(tmp_path, snapshot, SESSION, [["poll", _bumped(snapshot)], ["settle", None], ["delays", None]])
    (delays,) = [step["delays"] for step in out["steps"] if "delays" in step]
    assert 5000 not in delays


@needs_node
def test_the_harness_tracks_timer_deadlines_across_polls(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [
        *CLOSE_HELD, ["delays", None], ["acted", None],
        ["tick", 3000], ["delays", None], ["acted", None],
        ["poll", _bumped(snapshot)], ["settle", None], ["delays", None], ["acted", None],
        ["tick", 1999], ["delays", None], ["acted", None],
        ["tick", 1], ["delays", None], ["acted", None],
    ])
    assert [step["delays"] for step in out["steps"] if "delays" in step] == [[5000], [2000], [2000], [1], []]
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 0, 0, 0, 1]


@needs_node
def test_the_harness_rejects_disabled_and_hidden_controls_on_ordinary_actions(tmp_path: Path, seeded: dict,
                                                                              repeats: dict) -> None:
    send = "Send to all 3"
    blank = [OPEN_BULK, ["settle", None], ["type", ""]]
    for name, action in (("button", ["button", send]), ("focusbutton", ["focusbutton", send]),
                         ("double", ["double", send])):
        with pytest.raises(AssertionError, match="disabled"):
            _bulk(tmp_path / name, repeats, SESSION, [*blank, action])
    forced_btn = _bulk(tmp_path / "force-btn", repeats, SESSION, [*blank, ["force", send]])
    assert forced_btn["steps"][-1] == {"force": send, "disabled": True}

    row = _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok", "close"))
    row["pr"] = None
    no_pr = _sole(seeded, row)
    with pytest.raises(AssertionError, match="disabled"):
        _card(tmp_path / "press", no_pr, SESSION, [["press", ["data-act", "ok"]]])
    forced_tile = _card(tmp_path / "force-tile", no_pr, SESSION, [["force", ["data-act", "ok"]]])
    assert forced_tile["steps"][-1] == {"force": ["data-act", "ok"], "disabled": True}

    hidden_script = (
        "const host = document.getElementById('in-card');\n"
        "const wrap = document.createElement('div'); wrap.hidden = true;\n"
        "const btn = document.createElement('button'); btn.textContent = 'Hidden';\n"
        "btn.setAttribute('data-act', 'hidden-act'); wrap.appendChild(btn); host.appendChild(wrap);\n"
    )
    for name, action in (("h-btn", ["button", "Hidden"]), ("h-focus", ["focusbutton", "Hidden"]),
                         ("h-double", ["double", "Hidden"]), ("h-press", ["press", ["data-act", "hidden-act"]])):
        with pytest.raises(AssertionError, match="hidden"):
            run_harness(tmp_path / name, INBOX_HARNESS, hidden_script, seeded, "inbox", ["in-card"], [action])


@needs_node
def test_the_harness_timers_drains_delayed_polls_without_firing_regular_polls(tmp_path: Path, seeded: dict) -> None:
    script = (
        "setTimeout(() => fetch('status.json', {cache: 'no-store'}), 1500);\n"
        "const cancelled = setTimeout(() => fetch('status.json', {cache: 'no-store'}), 1500);\n"
        "clearTimeout(cancelled);\n"
        "setTimeout(() => fetch('status.json', {cache: 'no-store'}), 1500);\n"
        "setTimeout(() => fetch('status.json', {cache: 'no-store'}), 1000);\n"
    )
    out = run_harness(tmp_path, INBOX_HARNESS, script, seeded, "inbox", ["in-list"], [
        ["fetches", None], ["polls", None], ["timers", None], ["fetches", None], ["polls", None], ["timers", None],
        ["fetches", None], ["poll", _bumped(seeded)], ["fetches", None], ["polls", None],
    ])
    assert [step["fetches"] for step in out["steps"] if "fetches" in step] == [0, 1, 1, 3]
    assert [(step["polls"], step["pollSchedules"]) for step in out["steps"] if "polls" in step] == [
        (2, 3), (2, 3), (0, 3)]
    assert (out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (0, 3, 0, 0)


REFUSALS = [
    (409, {"error": "not-applicable"}, "This action no longer applies to the ticket. Nothing was posted."),
    (409, {"error": "no-target"}, "This ticket has no PR or issue to post on. Nothing was posted."),
    (403, {"error": "not-approver"}, "Only the factory's approver can act from the dashboard. Nothing was posted."),
    (400, {"error": "bad-words"}, "The server needs your words before it posts. Nothing was posted."),
    (404, {"error": "not-in-snapshot"},
     "The snapshot no longer lists this ticket; the next poll will catch up. Nothing was posted."),
    (503, {"error": "snapshot-unavailable"},
     "The dashboard cannot read the factory's snapshot right now. Nothing was posted."),
    (400, {"error": "bad-head"}, "The server did not accept the PR head the dashboard read. Nothing was posted."),
    (400, {"error": "bad-comment-id"},
     "The server did not accept the ask this answer replies to. Nothing was posted."),
    (400, {"error": "bad-action"}, "The server does not know this action. Nothing was posted."),
    (429, {"error": "rate-limited"},
     "GitHub is rate-limiting the dashboard; wait a minute, then send again. Nothing was posted."),
    (403, {"error": "read-only"}, "This dashboard is read-only. Nothing was posted."),
    (502, {"error": "github", "github_status": 422}, "GitHub refused the comment (HTTP 422). Nothing was posted."),
    (500, {"error": "something-new"}, "The server refused the action. Nothing was posted."),
    (None, None, "No confirmation came back, so this may have been posted. Check GitHub before you send it again."),
]


@needs_node
@pytest.mark.parametrize(("status", "body", "sentence"), REFUSALS)
def test_each_refusal_reads_in_words(tmp_path: Path, seeded: dict, status: int | None, body: dict | None,
                                     sentence: str) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id="C1", actions=("retry", "close")))
    api = (SESSION | _ask(_stop(("Requeue", "Requeued.")))
           | ({ACT_URL: {"status": status, "body": body}} if status else {}))
    out = _card(tmp_path, snapshot, api, [
        ["status", _bumped(snapshot)], ["polls", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None],
        ["timers", None], ["polls", None]])
    assert [(step["polls"], step["pollSchedules"]) for step in out["steps"] if "polls" in step] == [(1, 1), (1, 1)]
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (1, 1, 1, 0, 2)
    assert out["api"].count(ASK_URL) == 1
    card = _toast(out)
    assert sentence in card
    assert POSTED not in card
    for code in ("not-applicable", "no-target", "not-approver", "bad-words", "not-in-snapshot", "snapshot-unavailable",
                 "bad-head", "bad-comment-id", "bad-action", "rate-limited", "read-only",
                 "something-new", "network", "error"):
        assert code not in card.replace(sentence, "", 1), code


@needs_node
def test_a_moved_head_reads_in_words_and_sends_the_new_head(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok",)))
    moved = "b" * 40
    api = SESSION | {"/api/head": {"status": 200, "body": {"head": HEAD}},
                     ACT_URL: {"status": 409, "body": {"error": "head-changed", "head": moved}}}
    out = _now(tmp_path, snapshot, api, "ok", [["timers", None], ["press", ["data-act", "ok"]], ["settle", None],
                                               ["button", "Send now"], ["settle", None], ["timers", None]])
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (1, 1, 1, 0, 2)
    card = _toast(out)
    assert "The PR head moved to bbbbbbb. Check it, then send again to act on the new head." in card
    assert "head-changed" not in card
    assert [post["body"]["head"] for post in out["posts"] if post["url"] == ACT_URL] == [HEAD, moved]
    assert out["api"].count(HEAD_URL) == 1


WORDS_ACTIONS = ["request-changes", "change-criterion", "answer"]


def _words_row(seeded: dict, name: str) -> dict:
    why = next(why for why in WHYS if why in ACTIONS[name].applies)
    return _sole(seeded, _waiting(seeded["tickets"][0], why, actions=(name, "close")))


def _bar_ask(card: str) -> tuple[str, str]:
    lab, placeholder = re.search(
        r'<span class="in-note-lab">([^<]*)</span><input\b[^>]*placeholder="([^"]*)"', card).groups()
    return htmllib.unescape(lab), htmllib.unescape(placeholder)


def test_every_words_action_has_an_ask() -> None:
    words = [name for name, spec in ACTIONS.items() if spec.needs_words]
    assert all(inbox.OPTIONS[name].ask for name in words)
    assert {name: inbox.OPTIONS[name].ask for name in words} == {
        "request-changes": "Your words for Request changes.",
        "change-criterion": CRITERION_LABEL,
        "answer": ANSWER_LABEL,
    }


FORM_NAMES = ["inForm", "inOpen", "inDraw", "inCanSend", "inSaid", "inSend", "inSent", "inEnded"]


def test_the_inbox_script_has_no_per_option_form() -> None:
    script = read_asset("js/inbox.js")
    assert [name for name in FORM_NAMES if re.search(rf"\b{name}\b", script)] == []
    assert "IN.forms" not in script and not re.search(r"\bforms:", script)
    css = re.sub(r"\s+", "", inbox.CSS)
    assert [rule for rule in (".in-act{", ".in-act-form", ".in-act-out") if rule in css] == []


@needs_node
@pytest.mark.parametrize("name", WORDS_ACTIONS)
@pytest.mark.parametrize("draft", ["", "Use sqlite."])
def test_no_words_tile_opens_a_form_in_the_card(tmp_path: Path, seeded: dict, name: str, draft: str) -> None:
    undo = [["button", "Undo"], ["settle", None]] if draft else []
    out = _card(tmp_path, _words_row(seeded, name), SESSION | HEAD_OK | POSTS, [
        ["focus", NOTE_BAR], ["type", draft], ["press", ["data-act", name]], ["settle", None],
        ["snap", ["in-card"]], *undo, ["timers", None]])
    (snap,) = _snaps(out)
    card = snap["in-card"]
    assert [part for part in ("<textarea", ">Send</button>", "in-act-form", "in-act-out") if part in card] == []
    assert ACT_URL not in out["api"]


@needs_node
@pytest.mark.parametrize("name", WORDS_ACTIONS)
@pytest.mark.parametrize("draft", ["", "   ", "\n\t "])
def test_a_words_tile_with_a_blank_bar_asks_and_posts_nothing(tmp_path: Path, seeded: dict, name: str,
                                                              draft: str) -> None:
    out = _card(tmp_path, _words_row(seeded, name), SESSION | HEAD_OK | POSTS, [
        ["focus", NOTE_BAR], ["type", draft], ["press", ["data-act", name]], ["settle", None],
        ["focused", "data-note"], ["timers", None]])
    assert ACT_URL not in out["api"]
    assert out["hidden"]["in-toast"] is True
    assert {"focused": ["input", "bar"]} in out["steps"]
    ask = inbox.OPTIONS[name].ask
    assert _bar_ask(out["html"]["in-card"]) == (ask, ask)


@needs_node
def test_a_blank_words_click_leaves_an_earlier_held_act_held(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    out = _card(tmp_path, snapshot, SESSION | _ask(QUESTION) | POSTS, [
        *CLOSE_HELD, ["press", ["data-act", "answer"]], ["settle", None], ["acted", None], ["delays", None],
        ["snap", ["in-toast"]], ["button", "Undo"], ["settle", None], ["timers", None]])
    assert {"acted": 0} in out["steps"] and {"delays": [5000]} in out["steps"]
    (held,) = _snap_steps(out)
    assert held["hidden"]["in-toast"] is False
    assert "Close" in held["snap"]["in-toast"] and ">Undo</button>" in held["snap"]["in-toast"]
    assert ACT_URL not in out["api"]


@needs_node
@pytest.mark.parametrize(("name", "bound"), [
    ("answer", {"expect_comment_id": "C1"}),
    ("change-criterion", {"expect_comment_id": "C1"}),
    ("request-changes", {"head": HEAD}),
])
def test_a_words_tile_queues_the_bar_text_behind_undo(tmp_path: Path, seeded: dict, name: str, bound: dict) -> None:
    snapshot = _words_row(seeded, name)
    why = snapshot["tickets"][0]["wait"]["why"]
    queued = [["focus", NOTE_BAR], ["type", "Use sqlite."], ["press", ["data-act", name]], ["settle", None]]
    out = _card(tmp_path, snapshot, SESSION | HEAD_OK | POSTS, [
        *queued, ["snap", ["in-card", "in-toast"]], ["acted", None], ["focus", NOTE_BAR], ["value", None],
        ["tick", 5000], ["acted", None]])
    (held,) = _snaps(out)
    assert ">Undo</button>" in held["in-toast"] and ">Send now</button>" in held["in-toast"]
    assert _bar_ask(held["in-card"]) == ("Optional note", "Add a note for the next click")
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 1]
    assert {"value": ""} in out["steps"]
    assert [post["body"] for post in out["posts"] if post["url"] == ACT_URL] == [{
        "repo": "acme/app", "ticket_id": "W-1", "action": name, "expect_state": "waiting-max", "expect_why": why,
        "words": "Use sqlite.", **bound}]
    undone = _card(tmp_path / "undo", snapshot, SESSION | HEAD_OK | POSTS, [
        *queued, ["button", "Undo"], ["settle", None], ["focus", NOTE_BAR], ["value", None], ["timers", None]])
    assert {"value": "Use sqlite."} in undone["steps"]
    assert ACT_URL not in undone["api"]


UNSENT = [
    (409, {"error": "head-changed", "head": "b" * 40}),
    (429, {"error": "rate-limited"}),
    (502, {"error": "github", "github_status": 422}),
    (None, None),
]


@needs_node
@pytest.mark.parametrize("name", WORDS_ACTIONS)
@pytest.mark.parametrize(("status", "body"), UNSENT)
def test_a_words_send_that_posts_nothing_gives_the_words_back_to_the_bar(
        tmp_path: Path, seeded: dict, name: str, status: int | None, body: dict | None) -> None:
    api = SESSION | HEAD_OK | ({ACT_URL: {"status": status, "body": body}} if status else {})
    out = _card(tmp_path, _words_row(seeded, name), api, [
        ["focus", NOTE_BAR], ["type", "Fix header overlap at 600px."], ["press", ["data-act", name]], ["settle", None],
        ["button", "Send now"], ["settle", None], ["focus", NOTE_BAR], ["value", None]])
    assert [post["body"]["words"] for post in out["posts"] if post["url"] == ACT_URL] == [
        "Fix header overlap at 600px."]
    assert {"value": "Fix header overlap at 600px."} in out["steps"]


@needs_node
def test_request_changes_sends_its_words_again_to_a_moved_head(tmp_path: Path, seeded: dict) -> None:
    moved = "b" * 40
    api = SESSION | HEAD_OK | {ACT_URL: {"status": 409, "body": {"error": "head-changed", "head": moved}}}
    send = [["press", ["data-act", "request-changes"]], ["settle", None], ["button", "Send now"], ["settle", None]]
    out = _card(tmp_path, _words_row(seeded, "request-changes"), api, [
        ["focus", NOTE_BAR], ["type", "Fix header overlap at 600px."], *send, ["button", "Open"], *send])
    assert [(post["body"]["head"], post["body"]["words"]) for post in out["posts"] if post["url"] == ACT_URL] == [
        (HEAD, "Fix header overlap at 600px."), (moved, "Fix header overlap at 600px.")]


TYPED_WORDS = [["focus", NOTE_BAR], ["type", "Fix the gap."], ["press", ["data-act", "request-changes"]],
               ["settle", None]]


@needs_node
@pytest.mark.parametrize(("ended", "acts"), [
    ([*TYPED_WORDS, ["button", "Send now"]], ["request-changes"]),
    ([*CLOSE_HELD, *TYPED_WORDS], ["close"]),
])
def test_words_an_ended_sign_in_did_not_post_come_back_to_the_bar(tmp_path: Path, seeded: dict, ended: list,
                                                                   acts: list) -> None:
    api = SESSION | HEAD_OK | SIGNIN_FLOW | {ACT_URL: {"status": 401, "body": {"error": "not-signed-in"}}}
    api["/api/signin/poll"] = {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "c2"}}
    out = _card(tmp_path, _words_row(seeded, "request-changes"), api, [
        *ended, ["settle", None], ["button", "Sign in with GitHub"], ["timers", None], ["settle", None],
        ["focus", NOTE_BAR], ["value", None]])
    assert [post["body"]["action"] for post in out["posts"] if post["url"] == ACT_URL] == acts
    assert {"value": "Fix the gap."} in out["steps"]


@needs_node
def test_a_typed_note_is_sent_as_typed(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "visual-qa-review", comment_id=None,
                                      actions=("request-changes", "close")))
    api = SESSION | HEAD_OK | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _send(tmp_path, snapshot, api, "request-changes", "  Looks good.\n")
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == "  Looks good.\n"
    assert post["body"]["head"] == HEAD


def test_the_inbox_script_carries_no_cockpit_note() -> None:
    assert re.search(r"CK_NOTES|ckDefaultNote", read_asset("js/inbox.js")) is None


@needs_node
def test_a_held_criterion_change_is_dropped_when_a_poll_moves_the_stop(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "unsat", comment_id="101",
                                      actions=("change-criterion", "another-round")))
    later = _bumped(snapshot)
    later["tickets"][0]["wait"]["comment_id"] = "102"
    out = _card(tmp_path, snapshot, SESSION | POSTS, [
        ["focus", NOTE_BAR], ["type", "ac-1 allows 10 participants."], ["press", ["data-act", "change-criterion"]],
        ["settle", None], ["delays", None], ["poll", later], ["settle", None], ["timers", None]])
    assert {"delays": [5000]} in out["steps"]
    assert out["hidden"]["in-toast"] is True
    assert ACT_URL not in out["api"]


def test_the_live_send_fixture_offers_each_action_the_qa_scenario_drives(seeded: dict) -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures/dashboard_inbox_send/status.json").read_text(
        encoding="utf-8"))
    rows = fixture["tickets"]
    for row in rows:
        assert row["actions"] == applicable(Wait(row["wait"]["why"]), hand_off=True), row["ticket_id"]
    offered = {(row["ticket_id"], action) for row in rows for action in row["actions"]}
    assert {("7", "ok"), ("6", "close"), ("8", "answer"), ("9", "request-changes"),
            ("10", "change-criterion")} <= offered
    assert next(row for row in rows if row["ticket_id"] == "7")["pr"]
    placed = {key for _, _, keys in _groups(render_pages({**seeded, **fixture})["inbox.html"]) for key in keys}
    assert placed == {f"maxharris1/factory#{n}" for n in ("6", "7", "8", "9", "10")}


@needs_node
def test_changed_reloads_the_row(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    moved = _bumped(snapshot)
    moved["tickets"][0]["state"] = "waiting-max"
    moved["tickets"][0]["wait"] = {"why": "stuck", "comment_id": "C1", "detail": "Requeue the review."}
    moved["tickets"][0]["actions"] = ["retry", "close"]
    api = SESSION | _ask(QUESTION) | {ACT_URL: {"status": 409, "body": {"error": "changed"}}}
    out = _send(tmp_path, snapshot, api, "answer", "Use sqlite.", [["status", moved]])
    assert "This ticket moved since you opened it. The row is reloaded; read it again before you act." in _toast(out)
    card = out["text"]["in-card"]
    assert _acts(out["html"]["in-card"]) == [("retry", "Requeue"), ("close", "Close")]
    assert _unacted(out["html"]["in-list"]) == _list(render_pages(moved)["inbox.html"]).replace(
        'tabindex="0">', 'tabindex="0" aria-current="true">', 1)
    assert out["api"].count(ASK_URL) == 2
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (2, 2, 2, 0, 2)


@needs_node
def test_already_answered_reloads_the_row(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    answered = _bumped(snapshot)
    answered["tickets"][0]["wait"]["comment_id"] = "C2"
    second = "/api/ask?repo=acme%2Fapp&id=C2"
    api = (SESSION | _ask(QUESTION) | {ACT_URL: {"status": 409, "body": {"error": "already-answered"}},
                                       second: {"status": 200, "body": {"id": "C2", "author": "codex-bot",
                                                                        "url": COMMENT_URL, "text": "A new question.",
                                                                        "parsed": {}}}})
    out = _send(tmp_path, snapshot, api, "answer", "Use sqlite.", [["status", answered]])
    assert "Someone already answered this ask. The row is reloaded with what it waits on now." in _toast(out)
    card = out["text"]["in-card"]
    assert "A new question." in card and "codex-bot asks" in card
    assert out["api"].count(second) == 1
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (2, 2, 2, 0, 2)


@needs_node
@pytest.mark.parametrize(("error", "sentence"), [
    ("changed", "This ticket moved since you opened it. The row is reloaded; read it again before you act."),
    ("already-answered", "Someone already answered this ask. The row is reloaded with what it waits on now."),
])
def test_a_reload_keeps_its_words_in_the_toast_across_the_reload_poll(tmp_path: Path, seeded: dict, error: str,
                                                                       sentence: str) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", actions=("retry", "close")))
    moved = _bumped(snapshot)
    moved["tickets"][0]["wait"]["detail"] = "Requeue the review."
    api = SESSION | _ask(_stop(("Requeue", "Requeued."))) | {ACT_URL: {"status": 409, "body": {"error": error}}}
    out = _card(tmp_path, snapshot, api, [
        ["status", moved], ["fetches", None], ["polls", None], ["press", ["data-act", "close"]], ["settle", None],
        ["button", "Send now"], ["settle", None], ["timers", None], ["fetches", None], ["polls", None],
        ["snap", ["in-toast"]], ["poll", _bumped(moved)], ["settle", None], ["timers", None]])
    assert [step["fetches"] for step in out["steps"] if "fetches" in step] == [1, 2]
    assert [(step["polls"], step["pollSchedules"]) for step in out["steps"] if "polls" in step] == [(1, 1), (2, 2)]
    (reloaded,) = [step for step in out["steps"] if "snap" in step]
    assert sentence in reloaded["snap"]["in-toast"] and reloaded["hidden"]["in-toast"] is False
    assert sentence in _toast(out) and "Nothing was posted." not in out["text"]["in-toast"]
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (3, 1, 3, 0, 2)
    assert out["api"].count(ASK_URL) == 2


@needs_node
def test_other_refusals_do_not_reload(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(QUESTION) | {ACT_URL: {"status": 409, "body": {"error": "not-applicable"}}}
    out = _send(tmp_path, snapshot, api, "answer", "Use sqlite.", [["status", _bumped(snapshot)]])
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (1, 1, 1, 0, 2)
    assert out["api"].count(ASK_URL) == 1


SIGNED_OUT_ACT = "Sign in with GitHub to act on this row."
SIGN_IN_BUTTON = ">Sign in with GitHub</button>"
ENDED = "Your GitHub sign-in has ended. Sign in again, then send. Nothing was posted."


@needs_node
@pytest.mark.parametrize("why", ["stuck", "awaiting-ok", "visual-qa-review"])
def test_signed_out_offers_the_sign_in_on_a_row_with_no_ask_comment(tmp_path: Path, seeded: dict, why: str) -> None:
    actions = tuple(applicable(Wait(why), hand_off=False))
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], why, comment_id=None, actions=actions))
    out = _card(tmp_path, snapshot, SIGNED_OUT)
    assert SIGNED_OUT_ACT in out["text"]["in-card"]
    assert SIGN_IN_BUTTON in out["html"]["in-card"]
    assert HEAD_URL not in out["api"]


@needs_node
@pytest.mark.parametrize("comment_id", [None, "C1"])
def test_an_ended_head_read_offers_the_sign_in(tmp_path: Path, seeded: dict, comment_id: str | None) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=comment_id, actions=("ok",)))
    api = SESSION | _ask(QUESTION) | {"/api/head": {"status": 401, "body": {"error": "no-session"}}}
    out = _card(tmp_path, snapshot, api)
    card = out["html"]["in-card"]
    assert card.count(f'<p class="in-ask-note" role="status">{ENDED}</p>') == 1
    assert card.count(ENDED) == 1
    assert "in-act-out" not in card
    assert SIGN_IN_BUTTON in card


@needs_node
def test_signing_in_after_an_ended_head_read_reads_the_head_again(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", actions=("ok",)))
    api = SESSION | _ask(QUESTION) | {HEAD_URL: {"status": 401, "body": {"error": "no-session"}}}
    back = HEAD_OK | {
        "/api/signin": {"status": 200, "body": {"user_code": "AB-12",
                                                "verification_uri": "https://github.com/login/device", "interval": 5}},
        "/api/signin/poll": {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "c2"}}}
    out = _card(tmp_path, snapshot, api, [["answer", back], ["button", "Sign in with GitHub"], ["timers", None],
                                          ["settle", None]])
    assert out["api"].count(HEAD_URL) == 2
    card = out["html"]["in-card"]
    assert ENDED not in card and SIGN_IN_BUTTON not in card
    assert ("ok", inbox.OPTIONS["ok"].label) in _acts(card)


@needs_node
@pytest.mark.parametrize(("status", "body"), [
    (401, {"error": "no-session"}),
    (403, {"error": "csrf"}),
    (502, {"error": "github", "github_status": 401}),
    (502, {"error": "wrong-author"}),
])
def test_an_ended_sign_in_while_acting_offers_the_sign_in(tmp_path: Path, seeded: dict, status: int,
                                                          body: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok",)))
    api = SESSION | HEAD_OK | {ACT_URL: {"status": status, "body": body}}
    api["/api/signin"] = {"status": 200, "body": {"user_code": "AB-12", "verification_uri": "https://github.com/login/device",
                                                  "interval": 5}}
    api["/api/signin/poll"] = {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "c2"}}
    out = _now(tmp_path, snapshot, api, "ok", [["timers", None], ["polls", None], ["fetches", None], ["snap", ["in-toast"]],
                                               ["button", "Sign in with GitHub"], ["snap", ["in-toast"]],
                                               ["timers", None], ["settle", None]])
    assert {"fetches": 1} in out["steps"]
    assert {"polls": 1, "pollSchedules": 1} in out["steps"]
    assert (out["fetches"], out["polls"], out["pollSchedules"], out["timers"], out["intervals"]) == (1, 1, 1, 0, 2)
    ended, flow = _snaps(out)
    posted_as_another = body["error"] == "wrong-author"
    assert ("GitHub posted this, but not as you" in ended["in-toast"]) == posted_as_another
    assert (ENDED in ended["in-toast"]) != posted_as_another
    assert SIGN_IN_BUTTON in ended["in-toast"]
    assert DEVICE_CODE in flow["in-toast"] and SIGN_IN_BUTTON not in flow["in-toast"]
    assert out["hidden"]["in-toast"] is True


DEVICE_CODE = "<code>AB-12</code>"
SIGNIN_FLOW = {"/api/signin": {"status": 200, "body": {"user_code": "AB-12",
                                                       "verification_uri": "https://github.com/login/device"}}}


@needs_node
@pytest.mark.parametrize("path", ["flushed", "left-the-inbox"])
def test_an_ended_sign_in_offers_a_working_sign_in_after_the_toast_changes(tmp_path: Path, seeded: dict,
                                                                         path: str) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    api = SESSION | SIGNIN_FLOW | {ACT_URL: {"status": 401, "body": {"error": "no-session"}, "hold": True}}
    sent = [*CLOSE_HELD] if path == "flushed" else [["button", "Send now"], ["poll", _with_rows(seeded, [])]]
    out = _card(tmp_path, snapshot, api, [
        *RETRY_HELD, *sent, ["settle", None], ["release", None], ["snap", ["in-toast"]],
        ["button", "Sign in with GitHub"], ["snap", ["in-toast"]]])
    ended, flow = _snaps(out)
    assert "Requeue on app#W-1 (PR #7). Your GitHub sign-in has ended." in ended["in-toast"]
    assert SIGN_IN_BUTTON in ended["in-toast"] and "Sign out" not in ended["in-toast"]
    assert DEVICE_CODE in flow["in-toast"] and SIGN_IN_BUTTON not in flow["in-toast"]
    assert [post["body"]["action"] for post in out["posts"] if post["url"] == ACT_URL] == ["retry"]


def _rewaited(snapshot: dict, step: int, wait: dict | None, actions: tuple[str, ...]) -> dict:
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2 * step
    later["tickets"][0]["wait"] = wait
    later["tickets"][0]["actions"] = list(actions)
    return later


def _posted_then(tmp_path: Path, snapshot: dict, action: str, words: str, after: list) -> dict:
    api = SESSION | _ask(QUESTION) | HEAD_OK | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    return _card(tmp_path, snapshot, api, [["focus", NOTE_BAR], ["type", words], ["press", ["data-act", action]],
                                           ["settle", None], ["button", "Send now"], ["settle", None], *after])


@needs_node
def test_posted_does_not_follow_the_ticket_back_into_the_inbox(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "stuck", comment_id=None, actions=("retry", "close")))
    left = _rewaited(snapshot, 1, None, ())
    back = _rewaited(snapshot, 2, {"why": "stuck", "comment_id": None, "detail": None}, ("retry", "close"))
    out = _now(tmp_path, snapshot, SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}, "close",
               [["snap", ["in-toast"]], ["poll", left], ["settle", None], ["poll", back], ["settle", None], PICK,
                ["settle", None]])
    (posted,) = _snaps(out)
    assert POSTED in posted["in-toast"]
    assert out["hidden"]["in-toast"] is True and POSTED not in out["text"]["in-toast"]
    assert POSTED not in out["text"]["in-card"]
    assert f'href="{COMMENT_URL}"' not in out["html"]["in-card"]
    assert _acts(out["html"]["in-card"]) == [("retry", "Requeue"), ("close", "Close")]


@needs_node
def test_posted_does_not_stay_once_the_rows_wait_moves_on(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    moved = _rewaited(snapshot, 1, {"why": "awaiting-ok", "comment_id": None, "detail": None}, ("ok", "close"))
    out = _posted_then(tmp_path, snapshot, "answer", "Use sqlite.", [["poll", moved], ["settle", None]])
    assert POSTED not in out["text"]["in-toast"]
    assert _acts(out["html"]["in-card"]) == [("ok", "Merge OK"), ("close", "Close")]
    assert out["api"].count(HEAD_URL) == 1


ARTBOARD = Path(__file__).resolve().parents[1] / "tests/fixtures/dashboard/artboards/Main.dc.html"


def _owners(html: str) -> str:
    return re.search(r'<div class="in-owners" id="in-owners">(.*?)</div><div class="in-yours" id="in-yours">', html).group(1)


def _cells(owners: str) -> list[tuple[str, str, str, str]]:
    return [(key, count, htmllib.unescape(label), htmllib.unescape(note)) for key, count, label, note in re.findall(
        r'data-owner="([^"]*)"><span class="in-own-n[^"]*">([^<]*)</span><b>([^<]*)</b>'
        r'<span class="in-own-note">([^<]*)</span>', owners)]


def _feeder(items: list[dict]) -> dict:
    return {"eligible": len(items), "fed": 0, "waiting_capacity": 0, "waiting_blocked": 0, "items": items}


@pytest.fixture(scope="module")
def counted(stopped: dict) -> dict:
    snapshot = copy.deepcopy(stopped)
    snapshot["driver_inbox"] = [{"detail": "a"}, {"detail": "b"}]
    snapshot["attention"] = dict(snapshot.get("attention") or {}, driver={"more": 1})
    snapshot["feeder"] = _feeder([{"repo": "acme/app", "issue": str(n), "state": state, "blocked_by": []}
                                  for n, state in enumerate(("waiting-blocked", "waiting-blocked", "fed"))])
    snapshot["health"] = dict(snapshot["health"], known=True, components=[
        machine_test._row("waiter", "down"), machine_test._row("relay", "down", configured=False),
        machine_test._row("poller", "up")])
    return snapshot


def test_the_owner_cells_count_the_snapshot(counted: dict) -> None:
    html = render_pages(counted)["inbox.html"]
    owners = _owners(html)
    assert _cells(owners) == [
        ("yours", "4", "Yours", "a call only you can make"),
        ("driver", "3", "The driver's", "flagged for the driver"),
        ("another", "2", "On another ticket", "see what each one waits for →"),
        ("machine", "1", "The machine", "out of reach: fix it there →"),
    ]
    pulse = mc_shell.pulse_model(counted)
    assert (pulse.you, pulse.driver, pulse.down) == (4, 3, 1)
    assert re.findall(r'<a class="in-own" href="([^"]*)"', owners) == ["backlog.html", "machine.html"]
    assert re.findall(r'<button class="in-own" type="button" aria-pressed="([^"]*)" data-owner="([^"]*)">', owners) == [
        ("true", "yours"), ("false", "driver")]


def test_owner_cells_the_snapshot_cannot_count_read_unknown(empty: dict) -> None:
    snapshot = copy.deepcopy(empty)
    snapshot.pop("driver_inbox", None)
    snapshot["feeder"] = None
    snapshot["health"] = dict(snapshot["health"], known=False, components=[])
    assert [(key, count, note) for key, count, _, note in _cells(_owners(render_pages(snapshot)["inbox.html"]))] == [
        ("yours", "0", "a call only you can make"), ("driver", "unknown", "flagged for the driver"),
        ("another", "unknown", "see what each one waits for →"), ("machine", "unknown", "its state is unknown →")]


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "hostile", "every_why", "counted"])
def test_the_script_owner_cells_are_the_server_cells(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    out = _script(tmp_path, snapshot, ["in-owners", "in-list"])
    assert out["html"]["in-owners"] == _owners(render_pages(snapshot)["inbox.html"])


@needs_node
def test_the_card_reads_its_kind_and_the_facts_to_decide(tmp_path: Path, seeded: dict) -> None:
    row = dict(_waiting(seeded["tickets"][0], "stuck", comment_id=None, detail="the detail"), round=2)
    snapshot = _sole(seeded, row)
    snapshot["feeder"] = _feeder([
        {"repo": "acme/app", "issue": "9", "state": "waiting-blocked",
         "blocked_by": [{"kind": "ticket", "ref": "acme/app#7", "path": None, "note": None}]},
        {"repo": "acme/app", "issue": "10", "state": "waiting-blocked",
         "blocked_by": [{"kind": "ticket", "ref": "ACME/App#7", "path": None, "note": None}]},
        {"repo": "acme/app", "issue": "11", "state": "waiting-blocked",
         "blocked_by": [{"kind": "ticket", "ref": "acme/app#8", "path": None, "note": None}]},
    ])
    card = _card(tmp_path, snapshot, SESSION)["html"]["in-card"]
    assert '<span class="in-chip stop">stuck</span>' in card
    facts = re.findall(r'<span class="in-fk">([^<]*)</span><span class="in-fv">([^<]*)</span>', card)
    assert facts == [("where it stands", "waiting-max · round 2"),
                     ("holds up", "2 tickets wait on this one: app#9, app#10")]
    snapshot["feeder"]["items"] = []
    card = _card(tmp_path, snapshot, SESSION)["html"]["in-card"]
    assert ("holds up", "Nothing.") in re.findall(r'<span class="in-fk">([^<]*)</span><span class="in-fv">([^<]*)</span>', card)
    snapshot["feeder"] = None
    card = _card(tmp_path, snapshot, SESSION)["html"]["in-card"]
    assert "holds up" not in card


def test_every_kind_of_wait_has_a_chip() -> None:
    assert set(inbox.CHIPS) == {why for kind in inbox.KINDS for why in kind.whys}


ARTBOARD_SAMPLES = ("cleffy", "AUT-", "coo#", "NEW", "for all 11",
                    "Claude is on these", "no CI runner", "Change the criterion", "factory#796", "AUT-2288",
                    "were not captured", "Claude, the driver", "yours: answer it", "You can take any of them",
                    "factory#782", "factory#797", "factory#798", "owns these 29", "for this mock-up",
                    "which driver session", "ci.branches", "waited about four days", "product call")


def _main(html: str) -> str:
    return html[html.index('<main id="hud"'):html.index("</main>")]


@needs_node
@pytest.mark.parametrize("case", ["empty", "hostile", "every_why", "counted", "repeats", "driver_alone", "driver_and_yours"])
def test_no_artboard_sample_or_placeholder_is_rendered(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    main = _main(render_pages(snapshot)["inbox.html"])
    rows = inbox.waiting_rows(snapshot)
    pick = [["click", {"attr": {"data-key": inbox.row_key(rows[0])}}], ["settle", None]] if rows else []
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                      ["in-owners", "in-list", "in-card", "in-driver"], [["settle", None]] + pick + [DRIVER_TAB],
                      evals=SESSION)
    drawn = [htmllib.unescape(re.sub(r"<[^>]*>", " ", main))] + [out["text"][key] for key in out["text"]]
    for text in drawn:
        assert not re.search(r"\[[^\]]*\]", text), text
        assert not re.search(r"\+\s*new\b", text, re.I), text
        for sample in ARTBOARD_SAMPLES:
            assert sample not in text, sample
    for markup in [main, *out["html"].values()]:
        assert "NewTag" not in markup and "dc-import" not in markup, markup
    counts = [count for _, count, _, _ in _cells(_owners(render_pages(snapshot)["inbox.html"]))]
    driver_count = inbox.driver_waiting(snapshot)
    assert counts[0] == str(len(rows))
    assert counts[1] == ("unknown" if driver_count is None else str(driver_count))


def test_inbox_css_takes_the_artboards_values() -> None:
    board = re.sub(r":\s+", ":", re.sub(r";\s+", ";", ARTBOARD.read_text()))
    css = inbox.CSS
    for value in ("flex:1 1 220px", "flex:0 0 170px", "600 26px/1.15", "flex:1 1 380px", "max-width:480px",
                  "flex:999 1 600px", "flex:1 1 200px", "#0e0e14", "rgba(255,158,100,.5)", "padding:10px 14px 12px",
                  "padding:18px 20px 20px", "font-size:19px", "gap:2px 14px",
                  "padding:14px 16px 16px", "font-size:20px", "letter-spacing:-0.02em",
                  "font-size:16px;font-weight:500", "padding:7px 14px", "border:1px solid #414868",
                  "background:#13141c", "border-color:#7dcfff", "margin-top:8px", "font-size:14px;color:#a9b1d6",
                  "gap:6px 12px"):
        assert value in board, value
        assert value in css, value
    phone = css[css.index("@media (max-width:600px)"):]
    for rule in ("min-height:44px", "order:-1", "white-space:normal", '.in-own[data-owner="another"]',
                 '.in-own[data-owner="machine"]', ".in-opt-does", ".in-facts",
                 ".in-cause{padding:14px 12px}", ".in-cause-link", "margin-left:0", ".in-fk,.in-fv{flex:1 1 100%}"):
        assert rule in phone, rule


BULK_NOTE = "Another round from Mission Control."
REPEAT_HEAD = "Review stopped on a repeat"
OPEN_BULK = ["run", [REPEAT_HEAD, "round"]]
PASS_GROUP = "Pass group to driver"
ROUND = "Another round for repeats"


def _repeats(template: dict, n: int, actions: tuple[str, ...] = ("another-round", "close", "hand-off")) -> list[dict]:
    return [_waiting(template, "repeat-stop", comment_id=f"C{k}", ticket_id=f"R-{k}", actions=actions)
            for k in range(1, n + 1)]


@pytest.fixture(scope="module")
def repeats(seeded: dict) -> dict:
    return _with_rows(seeded, _repeats(seeded["tickets"][0], 3))


def _bulk(tmp_path: Path, snapshot: dict, api: dict, actions: list) -> dict:
    return run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                       ["in-list", "in-card"], [["settle", None], *actions], evals=api)


def _head_acts(html: str) -> dict[str, list[str]]:
    acts = {}
    for section in html.split('<section class="in-group" ')[1:]:
        label = htmllib.unescape(re.match(r'aria-label="([^"]*)"', section).group(1))
        head = section[:section.index("<ul")]
        acts[label] = [htmllib.unescape(text) for text in re.findall(
            r'<button class="in-bulk-btn" type="button" data-run="[a-z]+">([^<]*)</button>', head)]
    return acts


def _ids(html: str) -> list[str]:
    return [htmllib.unescape(shown) for shown in re.findall(r'<span class="in-id">([^<]*)</span>', html)]


def _results(html: str) -> list[str]:
    return [htmllib.unescape(re.sub(r"<[^>]*>", "", shown))
            for shown in re.findall(r'<span class="in-bulk-res">(.*?)</span></li>', html)]


@needs_node
@pytest.mark.parametrize(("offers", "round_shown"), [
    ((True,), False),
    ((True, True), True),
    ((True, True, True), True),
    ((True, False, False), False),
])
def test_another_round_for_repeats_needs_two_actionable_repeat_stops(tmp_path: Path, seeded: dict,
                                                                     offers: tuple[bool, ...], round_shown: bool) -> None:
    rows = _repeats(seeded["tickets"][0], len(offers))
    for row, offered in zip(rows, offers):
        row["actions"] = ["another-round", "close"] if offered else ["close"]
    list_html = _bulk(tmp_path, _with_rows(seeded, rows), SESSION, [])["html"]["in-list"]
    assert _head_acts(list_html) == {REPEAT_HEAD: [PASS_GROUP] + ([ROUND] if round_shown else [])}


@needs_node
@pytest.mark.parametrize("session", [SIGNED_OUT, {}])
def test_signed_out_draws_no_bulk_button(tmp_path: Path, repeats: dict, session: dict) -> None:
    list_html = _bulk(tmp_path, repeats, session, [])["html"]["in-list"]
    assert "in-bulk" not in list_html
    assert list_html == _list(render_pages(repeats)["inbox.html"])


@needs_node
def test_the_bulk_card_lists_the_tickets_and_sends_nothing_until_accepted(tmp_path: Path, seeded: dict,
                                                                          repeats: dict) -> None:
    more = _bumped(_with_rows(seeded, _repeats(seeded["tickets"][0], 4)))
    out = _bulk(tmp_path, repeats, SESSION, [OPEN_BULK, ["settle", None], ["value", None], ["snap", ["in-card"]],
                                             ["poll", more], ["settle", None], ["snap", ["in-list", "in-card"]],
                                             ["button", "Cancel"]])
    opened, polled = [step["snap"] for step in out["steps"] if "snap" in step]
    listed = _ids(_list(render_pages(repeats)["inbox.html"]))
    assert len(listed) == 3
    assert _ids(opened["in-card"]) == listed
    assert "Another round for 3 tickets" in opened["in-card"]
    assert {"value": BULK_NOTE} in out["steps"]
    assert _ids(polled["in-card"]) == listed
    assert len(_ids(polled["in-list"])) == 4
    assert _head_acts(polled["in-list"]) == {REPEAT_HEAD: [PASS_GROUP, ROUND]}
    assert out["html"]["in-card"] == EMPTY_CARD
    assert out["posts"] == []


@needs_node
def test_a_repeat_passed_to_the_driver_is_not_sent_from_the_bulk_card(tmp_path: Path, seeded: dict) -> None:
    snapshot = _with_rows(seeded, _repeats(seeded["tickets"][0], 2))
    moved = _bumped(snapshot)
    moved["tickets"][1]["owner"] = {"who": "driver", "note": "driver handles it"}
    out = _bulk(tmp_path, snapshot, SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}},
                [OPEN_BULK, ["settle", None], ["poll", moved], ["settle", None], ["snap", ["in-list", "in-card"]],
                 ["button", "Send to all 1"], ["settle", None]])
    (shot,) = [step["snap"] for step in out["steps"] if "snap" in step]
    listed = _list(render_pages(moved)["inbox.html"])
    assert _unacted(shot["in-list"]) == listed
    assert _ids(shot["in-list"]) == _ids(shot["in-card"])
    assert "R-1" in shot["in-list"] and "R-2" not in shot["in-list"] and "R-2" not in shot["in-card"]
    assert "Another round for 1 ticket" in shot["in-card"]
    assert "Send to all 1" in shot["in-card"] and "Send to all 2" not in shot["in-card"]
    assert shot["in-card"] != EMPTY_CARD
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1"]


@needs_node
def test_a_running_bulk_batch_does_not_post_a_repeat_passed_to_the_driver(tmp_path: Path, seeded: dict) -> None:
    snapshot = _with_rows(seeded, _repeats(seeded["tickets"][0], 3))
    moved = _bumped(snapshot)
    moved["tickets"][1]["owner"] = {"who": "driver", "note": "driver handles it"}
    answers = [{"status": 201, "body": {"url": COMMENT_URL}, "hold": True},
               {"status": 201, "body": {"url": COMMENT_URL}}]
    out = _bulk(tmp_path, snapshot, SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["button", "Send to all 3"], ["settle", None], ["poll", moved],
                 ["release", None], ["settle", None]])
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1", "R-3"]


@needs_node
def test_a_confirmed_bulk_send_keeps_the_wait_the_approver_confirmed(tmp_path: Path, seeded: dict) -> None:
    snapshot = _with_rows(seeded, _repeats(seeded["tickets"][0], 3))
    moved = _bumped(snapshot)
    moved["tickets"][1]["wait"]["comment_id"] = "NEXT-STOP"
    answers = [{"status": 201, "body": {"url": COMMENT_URL}, "hold": True},
               {"status": 201, "body": {"url": COMMENT_URL}},
               {"status": 201, "body": {"url": COMMENT_URL}}]
    out = _bulk(tmp_path, snapshot, SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["button", "Send to all 3"], ["settle", None], ["poll", moved],
                 ["release", None], ["settle", None]])
    assert out["posts"] == [{"url": ACT_URL, "body": {
        "repo": "acme/app", "ticket_id": f"R-{k}", "action": "another-round", "expect_state": "waiting-max",
        "expect_why": "repeat-stop", "expect_comment_id": f"C{k}", "words": BULK_NOTE}}
        for k in range(1, 4)]


@needs_node
def test_a_bulk_card_keeps_the_opened_wait_when_a_poll_moves_the_stop_before_send(tmp_path: Path, seeded: dict) -> None:
    snapshot = _with_rows(seeded, _repeats(seeded["tickets"][0], 3))
    moved = _bumped(snapshot)
    moved["tickets"][1]["wait"]["comment_id"] = "NEXT-STOP"
    answers = [{"status": 201, "body": {"url": COMMENT_URL}},
               {"status": 201, "body": {"url": COMMENT_URL}},
               {"status": 201, "body": {"url": COMMENT_URL}}]
    out = _bulk(tmp_path, snapshot, SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["poll", moved], ["settle", None],
                 ["button", "Send to all 3"], ["settle", None]])
    assert out["posts"] == [{"url": ACT_URL, "body": {
        "repo": "acme/app", "ticket_id": f"R-{k}", "action": "another-round", "expect_state": "waiting-max",
        "expect_why": "repeat-stop", "expect_comment_id": f"C{k}", "words": BULK_NOTE}}
        for k in range(1, 4)]


@needs_node
@pytest.mark.parametrize("words", ["", "   ", "\n\t "])
def test_bulk_send_is_disabled_with_a_blank_note(tmp_path: Path, repeats: dict, words: str) -> None:
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _bulk(tmp_path, repeats, api, [OPEN_BULK, ["settle", None], ["type", words], ["force", "Send to all 3"]])
    assert out["steps"][-1] == {"force": "Send to all 3", "disabled": True}
    assert out["posts"] == []


@needs_node
def test_bulk_sends_one_act_per_ticket_in_order_and_shows_each_result(tmp_path: Path, seeded: dict) -> None:
    rows = _repeats(seeded["tickets"][0], 5)
    rows[-1]["wait"]["comment_id"] = None
    answers = [{"status": 201, "body": {"url": COMMENT_URL}},
               {"status": 409, "body": {"error": "changed"}},
               {"status": 409, "body": {"error": "already-answered"}},
               {"status": 409, "body": {"error": "not-applicable"}},
               {"status": 502, "body": {"error": "github", "github_status": 502}}]
    out = _bulk(tmp_path, _with_rows(seeded, rows), SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["button", "Send to all 5"], ["settle", None]])
    assert out["posts"] == [{"url": ACT_URL, "body": {
        "repo": "acme/app", "ticket_id": f"R-{k}", "action": "another-round", "expect_state": "waiting-max",
        "expect_why": "repeat-stop", "expect_comment_id": f"C{k}" if k < 5 else None, "words": BULK_NOTE}}
        for k in range(1, 6)]
    assert out["maxInflight"] == 1
    card = out["html"]["in-card"]
    assert _results(card) == ["posted the comment ↗", "changed", "already answered", "not applicable",
                              "not confirmed: check GitHub before you send it again"]
    assert f'href="{COMMENT_URL}"' in card
    for code in ("already-answered", "not-applicable", "error"):
        assert code not in out["text"]["in-card"], code


BULK_POSTED = "posted the comment ↗"
ENDED_RESULT = "refused: Your GitHub sign-in has ended."
SIGN_IN = '<button type="button">Sign in with GitHub</button>'
PICK_REPEAT = ["click", {"attr": {"data-key": "acme/app#R-1"}}]
HELD_SIGN_OUT = {ASK_URL: {"hold": True, "status": 401, "body": {"error": "no-session"}}}


def _notice(html: str) -> str:
    found = re.findall(r'<p class="in-bulk-note">([^<]*)</p>', html)
    return htmllib.unescape(found[0]) if found else ""


def _shown(html: str, text: str) -> bool:
    return bool(re.search(rf'<button class="[^"]*" type="button">{re.escape(text)}</button>', html))


@needs_node
@pytest.mark.parametrize("ended", [
    pytest.param({"status": 401, "body": {"error": "no-session"}}, id="401"),
    pytest.param({"status": 403, "body": {"error": "csrf"}}, id="csrf"),
    pytest.param({"status": 502, "body": {"error": "github", "github_status": 401}}, id="github-401"),
    pytest.param({"status": 502, "body": {"error": "wrong-author"}}, id="wrong-author"),
])
def test_bulk_stops_at_an_ended_sign_in_and_counts_what_was_not_sent(tmp_path: Path, repeats: dict,
                                                                     ended: dict) -> None:
    answers = [{"status": 201, "body": {"url": COMMENT_URL}}, ended, {"status": 201, "body": {"url": COMMENT_URL}}]
    out = _bulk(tmp_path, repeats, SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["button", "Send to all 3"], ["settle", None],
                 ["snap", ["in-list", "in-card"]], ["poll", _bumped(repeats)], ["settle", None]])
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1", "R-2"]
    (ended_snap,) = [step["snap"] for step in out["steps"] if "snap" in step]
    result, unsent = ENDED_RESULT, "2 of 3 tickets were not sent."
    if ended["body"]["error"] == "wrong-author":  # GitHub took this one
        result, unsent = "posted, but not as you: check GitHub", "1 of 3 tickets was not sent."
    for card in (ended_snap["in-card"], out["html"]["in-card"]):
        assert _results(card) == [BULK_POSTED, result, "not sent"]
        assert _notice(card) == f"Your GitHub sign-in has ended. {unsent}"
        assert SIGN_IN in card
        assert _shown(card, "Done") and not _shown(card, "Send to all 3") and not _shown(card, "Cancel")
    assert "in-bulk" not in out["html"]["in-list"]


@needs_node
def test_bulk_stops_before_the_next_ticket_once_the_page_signed_out(tmp_path: Path, repeats: dict) -> None:
    posted = {"status": 201, "body": {"url": COMMENT_URL}}
    out = _bulk(tmp_path, repeats, SESSION | HELD_SIGN_OUT | {ACT_URL: [posted, posted | {"hold": True}, posted]},
                [PICK_REPEAT, ["settle", None], OPEN_BULK, ["settle", None], ["button", "Send to all 3"],
                 ["settle", None], ["release", None], ["release", None], ["poll", _bumped(repeats)],
                 ["settle", None]])
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1", "R-2"]
    card = out["html"]["in-card"]
    assert _results(card) == [BULK_POSTED, BULK_POSTED, "not sent"]
    assert _notice(card) == "Your GitHub sign-in has ended. 1 of 3 tickets was not sent."
    assert SIGN_IN in card and _shown(card, "Done")


@needs_node
def test_bulk_counts_none_unsent_when_the_page_signed_out_during_the_last_ticket(tmp_path: Path,
                                                                                repeats: dict) -> None:
    posted = {"status": 201, "body": {"url": COMMENT_URL}}
    out = _bulk(tmp_path, repeats, SESSION | HELD_SIGN_OUT | {ACT_URL: [posted, posted, posted | {"hold": True}]},
                [PICK_REPEAT, ["settle", None], OPEN_BULK, ["settle", None], ["button", "Send to all 3"],
                 ["settle", None], ["release", None], ["release", None], ["poll", _bumped(repeats)],
                 ["settle", None]])
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1", "R-2", "R-3"]
    card = out["html"]["in-card"]
    assert _results(card) == [BULK_POSTED] * 3
    assert _notice(card) == "Your GitHub sign-in has ended. 0 of 3 tickets were not sent."
    assert SIGN_IN in card and _shown(card, "Done")


@needs_node
def test_bulk_confirm_counts_every_ticket_unsent_once_the_page_signed_out(tmp_path: Path, repeats: dict) -> None:
    out = _bulk(tmp_path, repeats, SESSION | HELD_SIGN_OUT,
                [PICK_REPEAT, ["settle", None], OPEN_BULK, ["settle", None], ["snap", ["in-card"]],
                 ["release", None], ["poll", _bumped(repeats)], ["settle", None], ["force", "Send to all 3"]])
    (opened,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert SIGN_IN not in opened["in-card"] and _notice(opened["in-card"]) == ""
    card = out["html"]["in-card"]
    assert SIGN_IN in card
    assert _notice(card) == "Your GitHub sign-in has ended. 3 of 3 tickets were not sent."
    assert _results(card) == ["not sent"] * 3
    assert out["steps"][-1] == {"force": "Send to all 3", "disabled": True}
    assert out["posts"] == []
    assert out["steps"][-1] == {"force": "Send to all 3", "disabled": True}
    assert out["posts"] == []


@needs_node
def test_bulk_ended_after_a_changed_ticket_still_polls_once(tmp_path: Path, repeats: dict) -> None:
    answers = [{"status": 409, "body": {"error": "changed"}}, {"status": 401, "body": {"error": "no-session"}}]
    out = _bulk(tmp_path, repeats, SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["fetches", None], ["polls", None], ["button", "Send to all 3"],
                 ["settle", None], ["timers", None], ["fetches", None], ["polls", None]])
    before, after = [step["fetches"] for step in out["steps"] if "fetches" in step]
    before_polls, after_polls = [step for step in out["steps"] if "polls" in step]
    assert after - before == 1
    assert after_polls["polls"] - before_polls["polls"] == 1
    assert after_polls["pollSchedules"] - before_polls["pollSchedules"] == 1
    assert out["timers"] == 0
    assert out["intervals"] == 2
    assert len(out["posts"]) == 2
    assert _results(out["html"]["in-card"]) == ["changed", ENDED_RESULT, "not sent"]


@needs_node
@pytest.mark.parametrize(("errors", "polls"), [
    (("changed", "already-answered", None), 1),
    ((None, None, None), 0),
    (("not-applicable", "not-approver", None), 0),
])
def test_bulk_polls_once_on_changed_or_already_answered(tmp_path: Path, repeats: dict,
                                                        errors: tuple[str | None, ...], polls: int) -> None:
    answers = [{"status": 409, "body": {"error": error}} if error else {"status": 201, "body": {"url": COMMENT_URL}}
               for error in errors]
    out = _bulk(tmp_path, repeats, SESSION | {ACT_URL: answers},
                [OPEN_BULK, ["settle", None], ["fetches", None], ["polls", None], ["button", "Send to all 3"],
                 ["settle", None], ["timers", None], ["fetches", None], ["polls", None]])
    before, after = [step["fetches"] for step in out["steps"] if "fetches" in step]
    before_polls, after_polls = [step for step in out["steps"] if "polls" in step]
    assert after - before == polls
    assert after_polls["polls"] - before_polls["polls"] == polls
    assert after_polls["pollSchedules"] - before_polls["pollSchedules"] == polls
    assert out["timers"] == 0
    assert out["intervals"] == 2
    assert len(out["posts"]) == 3


@needs_node
def test_bulk_double_click_sends_once(tmp_path: Path, repeats: dict) -> None:
    api = SESSION | {ACT_URL: [{"status": 201, "body": {"url": COMMENT_URL}}] * 6}
    out = _bulk(tmp_path, repeats, api, [OPEN_BULK, ["settle", None], ["double", "Send to all 3"], ["settle", None]])
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1", "R-2", "R-3"]


QUESTION_HEAD = "A question for you"
OPEN_PASS = ["run", [QUESTION_HEAD, "pass"]]
BUSY = "The factory is busy; the rest send after the next poll."


def _questions(template: dict, ages: tuple[int, ...], repos: tuple[str, ...] | None = None) -> list[dict]:
    rows = []
    for k, age in enumerate(ages, start=1):
        row = _waiting(template, "question", comment_id=f"C{k}", ticket_id=f"Q-{k}", actions=("answer", "close"))
        row.update(state_age_seconds=age, repo=(repos or ("acme/app",) * len(ages))[k - 1])
        rows.append(row)
    return rows


def _group_pass_body(row: dict, note: str) -> dict:
    return {"target": "owner", "op": "pass", "repo": row["repo"], "ticket_id": row["ticket_id"], "subject": "wait",
            "expect": {"state": "waiting-max", "why": row["wait"]["why"], "comment_id": row["wait"]["comment_id"]},
            "note": note}


@needs_node
@pytest.mark.parametrize("note", ["", "hold these for the driver"])
def test_pass_group_posts_one_pass_per_visible_row(tmp_path: Path, seeded: dict, note: str) -> None:
    template = seeded["tickets"][0]
    first, second, third = _questions(template, (100, 3000, 2000))
    stuck = _waiting(template, "stuck", comment_id=None, ticket_id="S-1", actions=("retry", "close"))
    snapshot = _with_flags(_with_rows(seeded, [first, second, third, stuck]), [])
    typed = [["type", note]] if note else []
    out = _bulk(tmp_path, snapshot, SESSION | {PASS_URL: _queued("p1", "p2", "p3")},
                [OPEN_PASS, ["settle", None], ["snap", ["in-card"]], *typed, ["button", "Send to all 3"],
                 ["settle", None]])
    (opened,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert "Pass 3 tickets to the driver" in opened["in-card"]
    assert f'maxlength="{NOTE_LIMIT}"' in opened["in-card"]
    assert [shown.split(" ")[0] for shown in _ids(opened["in-card"])] == ["app#Q-2", "app#Q-3", "app#Q-1"]
    assert out["posts"] == [{"url": PASS_URL, "body": _group_pass_body(row, note)}
                            for row in (second, third, first)]
    assert out["maxInflight"] == 1
    assert _results(out["html"]["in-card"]) == [QUEUED] * 3


@needs_node
@pytest.mark.parametrize(("chip", "shown"), [
    (["click", {"attr": {"data-repo": "acme/app"}}], ["Q-1", "Q-3"]),
    (["click", {"attr": {"data-filter": "unblocks"}}], ["Q-2"]),
], ids=["repo", "unblocks"])
def test_pass_group_sends_only_the_filtered_rows(tmp_path: Path, seeded: dict, chip: list, shown: list[str]) -> None:
    rows = _questions(seeded["tickets"][0], (3000, 2000, 1000), ("acme/app", "other/lib", "acme/app"))
    snapshot = _with_flags(_with_rows(seeded, rows), [])
    snapshot["feeder"] = _feeder([_hold("50", "other/lib#Q-2")])
    out = _bulk(tmp_path, snapshot, SESSION | {PASS_URL: _queued("p1", "p2", "p3")},
                [chip, ["settle", None], OPEN_PASS, ["settle", None], ["snap", ["in-card"]],
                 ["button", f"Send to all {len(shown)}"], ["settle", None]])
    (opened,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert [shown_id.split("#")[1].split(" ")[0] for shown_id in _ids(opened["in-card"])] == shown
    assert [post["body"]["ticket_id"] for post in out["posts"]] == shown


@needs_node
def test_pass_group_shows_each_rows_result_and_a_refused_pass_in_words(tmp_path: Path, seeded: dict) -> None:
    rows = _questions(seeded["tickets"][0], (4000, 3000, 2000, 1000))
    snapshot = _with_flags(_with_rows(seeded, rows), [])
    answers = [*_queued("p1"), {"status": 409, "body": {"error": "changed"}},
               {"status": 404, "body": {"error": "not-in-snapshot"}}, *_queued("p4")]
    landed = _with_settings(_with_settings(snapshot, _owner_pass("p1", "applied", None)),
                            _owner_pass("p4", "refused", "not-waiting"))
    out = _bulk(tmp_path, snapshot, SESSION | {PASS_URL: answers},
                [OPEN_PASS, ["settle", None], ["button", "Send to all 4"], ["settle", None], ["snap", ["in-card"]],
                 ["poll", landed], ["settle", None]])
    (queued,) = [step["snap"] for step in out["steps"] if "snap" in step]
    gone = "refused: The snapshot no longer lists this ticket; the next poll will catch up."
    assert _results(queued["in-card"]) == [QUEUED, "changed", gone, QUEUED]
    assert _results(out["html"]["in-card"]) == ["applied", "changed", gone,
                                                "refused: The ticket no longer waits on you."]
    for code in ("not-waiting", "not-in-snapshot", "error"):
        assert code not in out["text"]["in-card"], code


@needs_node
def test_pass_group_waits_when_busy_and_sends_after_the_next_poll(tmp_path: Path, seeded: dict) -> None:
    rows = _questions(seeded["tickets"][0], (3000, 2000, 1000))
    snapshot = _with_flags(_with_rows(seeded, rows), [])
    answers = [*_queued("p1"), {"status": 429, "body": {"error": "busy"}}, *_queued("p2", "p3")]
    out = _bulk(tmp_path, snapshot, SESSION | {PASS_URL: answers},
                [OPEN_PASS, ["settle", None], ["button", "Send to all 3"], ["settle", None], ["posted", None],
                 ["snap", ["in-card"]], ["poll", _bumped(snapshot)], ["settle", None]])
    (waiting,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert {"posted": 2} in out["steps"]
    assert BUSY in htmllib.unescape(waiting["in-card"])
    assert _results(waiting["in-card"]) == [QUEUED, "", ""]
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["Q-1", "Q-2", "Q-2", "Q-3"]
    assert _results(out["html"]["in-card"]) == [QUEUED] * 3
    assert BUSY not in out["text"]["in-card"]


def _handed(snapshot: dict, step: int, owners: tuple[str, ...], results: list[dict],
            span: tuple[int, int] = (0, 0)) -> dict:
    fresh = _polled(snapshot, step, [], results)
    fresh["settings"].update(start=span[0], end=span[1])
    for row, who in zip(fresh["tickets"], owners):
        row["owner"] = {"who": who, "note": ""}
    return fresh


UNLOGGED = "unknown: its result left the settings log"
SENT_AT_END = 1000
KEPT_SPAN = (SENT_AT_END, 9000)
LEFT_SPAN = (SENT_AT_END + 1, 9000)


def _logged_from(snapshot: dict, end: int) -> dict:
    fresh = copy.deepcopy(snapshot)
    fresh["settings"] = {"results": [], "start": 0, "end": end}
    return fresh


def _later(target: str, field: str) -> list[dict]:
    return _asked([{"id": f"other-{n}", "target": target, "field": field, "result": "applied", "error": None}
                   for n in range(dashboard.SETTINGS_RESULTS)], LOGGED_AT)


INTAKE = ("intake", "paused")
SIGNINS = ("account", "signin")


@needs_node
@pytest.mark.parametrize("kind", [INTAKE, SIGNINS], ids=["intake", "broker"])
def test_pass_group_shows_unknown_only_once_the_log_moved_past_its_posts(tmp_path: Path, seeded: dict,
                                                                        kind: tuple[str, str]) -> None:
    later = _later(*kind)
    rows = _questions(seeded["tickets"][0], (3000, 2000, 1000))
    snapshot = _logged_from(_with_flags(_with_rows(seeded, rows), []), SENT_AT_END)
    owners = ("driver", "driver", "approver")
    out = _bulk(tmp_path, snapshot, SESSION | {PASS_URL: _queued_at("p1", "p2", "p3")},
                [OPEN_PASS, ["settle", None], ["button", "Send to all 3"], ["settle", None],
                 ["poll", _handed(snapshot, 1, owners, later, KEPT_SPAN)], ["settle", None], ["snap", ["in-card"]],
                 ["poll", _handed(snapshot, 2, owners, later, LEFT_SPAN)], ["settle", None],
                 ["poll", _handed(snapshot, 3, owners, later, LEFT_SPAN)], ["settle", None]])
    (kept,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["Q-1", "Q-2", "Q-3"]
    assert _results(kept["in-card"]) == [QUEUED] * 3
    assert _results(out["html"]["in-card"]) == [UNLOGGED] * 3


@needs_node
def test_pass_group_shows_a_refusal_that_lands_after_the_log_moved_on(tmp_path: Path, seeded: dict) -> None:
    rows = _questions(seeded["tickets"][0], (3000,))
    snapshot = _logged_from(_with_flags(_with_rows(seeded, rows), []), SENT_AT_END)
    later = _later(*INTAKE)
    refused = [*later[1:], _owner_pass("p1", "refused", "already-passed")]
    out = _bulk(tmp_path, snapshot, SESSION | {PASS_URL: _queued_at("p1")},
                [OPEN_PASS, ["settle", None], ["button", "Send to all 1"], ["settle", None],
                 ["poll", _handed(snapshot, 1, ("driver",), later, LEFT_SPAN)], ["settle", None],
                 ["snap", ["in-card"]], ["poll", _handed(snapshot, 2, ("driver",), refused, LEFT_SPAN)],
                 ["settle", None]])
    (left,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert _results(left["in-card"]) == [UNLOGGED]
    assert _results(out["html"]["in-card"]) == ["already passed to the driver"]


@needs_node
@pytest.mark.parametrize(("owner", "kind"), [("driver", INTAKE), ("approver", INTAKE), ("driver", SIGNINS)],
                         ids=["passed-intake", "waiting-intake", "passed-broker"])
def test_a_single_pass_shows_unknown_once_the_log_moved_past_it(tmp_path: Path, seeded: dict, owner: str,
                                                                kind: tuple[str, str]) -> None:
    later = _later(*kind)
    question = _waiting(seeded["tickets"][0], "question", comment_id="C1", actions=("answer", "close"))
    snapshot = _logged_from(_with_flags(_with_rows(seeded, [question]), []), SENT_AT_END)
    line = f'class="in-pass-out muted" role="status">{UNLOGGED}</p>'
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
        ["in-owners", "in-list", "in-card", "in-driver"],
        [["settle", None], PICK, ["settle", None], ["button", LET_DRIVER], ["settle", None],
         ["poll", _handed(snapshot, 1, (owner,), later, KEPT_SPAN)], ["settle", None],
         ["snap", ["in-card", "in-driver"]],
         ["poll", _handed(snapshot, 2, (owner,), later, LEFT_SPAN)], ["settle", None],
         *([DRIVER_TAB, ["settle", None]] if owner == "driver" else [])],
        evals=SESSION | _ask(QUESTION) | {PASS_URL: _queued_at("pass-q")})
    (kept,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert QUEUED in "".join(kept.values()) and UNLOGGED not in "".join(kept.values())
    shown = out["html"]["in-driver"] if owner == "driver" else out["html"]["in-card"]
    assert line in shown and QUEUED not in shown and "applied" not in shown


@needs_node
@pytest.mark.parametrize("session", [SESSION, SIGNED_OUT])
def test_another_round_sits_beside_pass_group(tmp_path: Path, seeded: dict, session: dict) -> None:
    template = seeded["tickets"][0]
    rows = _repeats(template, 2) + _questions(template, (500,)) + [
        _waiting(template, "stuck", comment_id=None, ticket_id="S-1", actions=("retry", "close"))]
    snapshot = _with_rows(seeded, rows)
    list_html = _bulk(tmp_path, snapshot, session, [])["html"]["in-list"]
    if session is SIGNED_OUT:
        assert "data-run" not in list_html
        assert list_html == _list(render_pages(snapshot)["inbox.html"])
        return
    assert _head_acts(list_html) == {REPEAT_HEAD: [PASS_GROUP, ROUND], QUESTION_HEAD: [PASS_GROUP],
                                     "Stopped, needs a call": [PASS_GROUP]}
    assert ('<div class="in-head-acts"><button class="in-bulk-btn" type="button" data-run="pass">'
            f'{PASS_GROUP}</button><button class="in-bulk-btn" type="button" data-run="round">{ROUND}</button></div>'
            ) in list_html


@needs_node
def test_another_round_for_repeats_sends_only_the_visible_repeats(tmp_path: Path, seeded: dict) -> None:
    rows = _repeats(seeded["tickets"][0], 3)
    rows[1]["repo"] = "other/lib"
    out = _bulk(tmp_path, _with_rows(seeded, rows), SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}},
                [["click", {"attr": {"data-repo": "acme/app"}}], ["settle", None], OPEN_BULK, ["settle", None],
                 ["snap", ["in-card"]], ["button", "Send to all 2"], ["settle", None]])
    (opened,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert [shown.split(" ")[0] for shown in _ids(opened["in-card"])] == ["app#R-1", "app#R-3"]
    assert [post["body"]["ticket_id"] for post in out["posts"]] == ["R-1", "R-3"]


PACK = Path(__file__).resolve().parent / "fixtures/dashboard_inbox_driver/status.json"
DRIVER_TAB = ["click", {"attr": {"data-owner": "driver"}}]
TABS = ["in-owners", "in-list", "in-yours", "in-driver"]


@pytest.fixture(scope="module")
def driver(seeded: dict) -> dict:
    return {**seeded, **json.loads(PACK.read_text())}


@pytest.fixture(scope="module")
def driver_alone(empty: dict) -> dict:
    return {**empty, **json.loads(PACK.read_text())}


@pytest.fixture(scope="module")
def driver_and_yours(every_why: dict) -> dict:
    return {**every_why, **json.loads(PACK.read_text())}


def _with_flags(snapshot: dict, flags: list[dict] | None, more: int = 0) -> dict:
    out = copy.deepcopy(snapshot)
    if flags is None:
        out.pop("driver_inbox", None)
    else:
        out["driver_inbox"] = flags
    out["attention"] = dict(out.get("attention") or {}, driver={"count": len(flags or []) + more, "more": more})
    return out


def _causes(panel: str) -> list[dict]:
    found = []
    for key, label, body in re.findall(
            r'<section class="in-cause" data-cause="([^"]*)" aria-label="([^"]*)">(.*?)</section>', panel, flags=re.S):
        head = re.search(r'<b class="in-cause-n">([^<]*)</b><h2 class="in-cause-title">([^<]*)</h2>(.*?)</div>', body)
        found.append({"key": htmllib.unescape(key), "label": htmllib.unescape(label), "n": int(head.group(1)),
                      "title": htmllib.unescape(head.group(2)),
                      "links": re.findall(r'<a class="in-cause-link" href="([^"]*)">([^<]*)</a>', head.group(3)),
                      "what": [htmllib.unescape(w) for w in re.findall(r'<span class="in-what">([^<]*)</span>', body)],
                      "chips": re.findall(r'<span class="in-chip ([a-z]+)">([^<]*)</span>', head.group(3)),
                      "facts": _facts(body)})
    return found


def _facts(body: str) -> dict[str, list[str]]:
    facts = {}
    for label, value in re.findall(
            r'<div class="in-fact"><span class="in-fk">([^<]*)</span><span class="in-fv">(.*?)</span></div>', body):
        lines = re.findall(r'<span class="in-(?:what|who)">([^<]*)</span>', value) or [value]
        facts[label] = [htmllib.unescape(line) for line in lines]
    return facts


def _drawn(tmp_path: Path, snapshot: dict, after: list | None = None) -> dict:
    return _script(tmp_path, snapshot, TABS, [DRIVER_TAB] + (after or []))


def test_the_page_carries_a_hidden_driver_panel_and_two_tab_buttons(driver: dict) -> None:
    html = render_pages(driver)["inbox.html"]
    assert '<section class="in-driver" id="in-driver" aria-label="The driver&#x27;s flags" hidden></section>' in html
    assert html.index('id="in-yours"') < html.index('id="in-driver"')
    owners = _owners(html)
    assert owners.count("<button ") == 2 and owners.count("<a ") == 2


@needs_node
def test_the_driver_tab_counts_every_open_flag_once(tmp_path: Path, driver: dict) -> None:
    out = _drawn(tmp_path, driver)
    cells = {key: count for key, count, _, _ in _cells(out["html"]["in-owners"])}
    assert cells["driver"] == str(driver["attention"]["driver"]["count"]) == "13"
    assert 'aria-pressed="true" data-owner="driver"' in out["html"]["in-owners"]
    assert 'aria-pressed="false" data-owner="yours"' in out["html"]["in-owners"]
    assert (out["hidden"]["in-driver"], out["hidden"]["in-yours"]) == (False, True)
    assert "The driver owns these 13." in out["text"]["in-driver"]
    groups = _causes(out["html"]["in-driver"])
    assert [(g["key"], g["n"]) for g in groups] == [("gate", 3), ("ci", 2), ("cap", 2), ("intake", 1), ("slow-cycle", 1)]
    assert sum(g["n"] for g in groups) == len(driver["driver_inbox"]) == 9
    assert all(g["n"] == len(g["what"]) and g["label"] == g["title"] for g in groups)
    placed = [(flag["source"], flag["reason"]) for flag in driver["driver_inbox"]
              for g in groups for what in g["what"] if what == f"app{flag['source']} · {flag['detail']}"]
    assert sorted(placed) == sorted((flag["source"], flag["reason"]) for flag in driver["driver_inbox"])
    assert groups[-1]["title"] == "slow-cycle" and groups[-1]["links"] == []
    assert {g["key"]: [href for href, _ in g["links"]] for g in groups} == {
        "gate": ["backlog.html"], "ci": [f"{FLOOR_PAGE}#fl-ci"], "cap": [], "intake": ["backlog.html"],
        "slow-cycle": []}


@needs_node
def test_a_reason_named_like_a_cause_key_gets_its_own_group(tmp_path: Path, driver: dict) -> None:
    flags = [dict(driver["driver_inbox"][3], reason="ci", detail="x"), dict(driver["driver_inbox"][3], detail="")]
    groups = _causes(_drawn(tmp_path, _with_flags(driver, flags))["html"]["in-driver"])
    assert [(g["title"], g["n"], g["links"] != [], g["what"]) for g in groups] == [
        ("CI never started on a pushed head", 1, True, ["app#304"]), ("ci", 1, False, ["app#304 · x"])]


def test_a_table_reason_is_a_reason_the_factory_raises() -> None:
    lib = Path(__file__).resolve().parents[1] / "lib"
    sources = [path.read_text() for path in lib.rglob("*.py") if path != lib / "dashboard_pages/inbox.py"]
    for cause in inbox.CAUSES:
        for reason in cause.reasons:
            assert any(f'"{reason}"' in text or f"'{reason}'" in text for text in sources), reason


@needs_node
@pytest.mark.parametrize(("more", "footer"), [(4, "4 more flags are not listed in the snapshot."),
                                              (1, "1 more flag is not listed in the snapshot."), (0, None)])
def test_more_flags_than_listed_says_how_many(tmp_path: Path, driver: dict, more: int, footer: str | None) -> None:
    panel = _drawn(tmp_path, _with_flags(driver, driver["driver_inbox"], more))["html"]["in-driver"]
    assert re.findall(r'<p class="in-dr-more">([^<]*)</p>', panel) == ([footer] if footer else [])


@needs_node
def test_the_pack_says_how_many_flags_are_not_listed(tmp_path: Path, driver: dict) -> None:
    assert "4 more flags are not listed in the snapshot." in _drawn(tmp_path, driver)["text"]["in-driver"]


@needs_node
@pytest.mark.parametrize(("flags", "html"), [
    (None, '<p class="empty">The snapshot does not publish the driver&#x27;s flags.</p>'),
    ([], '<p class="empty">Nothing is flagged for the driver.</p>'),
])
def test_an_empty_driver_tab_says_why(tmp_path: Path, driver: dict, flags: list | None, html: str) -> None:
    out = _drawn(tmp_path, _with_flags(driver, flags))
    assert out["html"]["in-driver"] == html
    assert out["hidden"]["in-driver"] is False


@needs_node
def test_a_snapshot_with_no_owner_keeps_the_empty_driver_message(tmp_path: Path, seeded: dict) -> None:
    out = _drawn(tmp_path, _with_flags(_with_rows(seeded, []), []))
    assert out["hidden"]["in-driver"] is False
    assert out["html"]["in-driver"] == '<p class="empty">Nothing is flagged for the driver.</p>'
    assert "The driver owns these" not in out["text"]["in-driver"]
    assert "grouped by cause" not in out["text"]["in-driver"]


@needs_node
def test_the_driver_tab_survives_a_poll(tmp_path: Path, driver: dict) -> None:
    later = _with_flags(driver, driver["driver_inbox"][:2])
    later["generated_at_epoch"] += 2
    out = _drawn(tmp_path, driver, [["poll", later]])
    assert 'aria-pressed="true" data-owner="driver"' in out["html"]["in-owners"]
    assert (out["hidden"]["in-driver"], out["hidden"]["in-yours"]) == (False, True)
    assert [(g["key"], g["n"]) for g in _causes(out["html"]["in-driver"])] == [("gate", 2)]


@needs_node
def test_the_yours_tab_shows_the_list_again(tmp_path: Path, driver: dict) -> None:
    out = _drawn(tmp_path, driver, [["click", {"attr": {"data-owner": "yours"}}]])
    assert out["html"]["in-owners"] == _owners(render_pages(driver)["inbox.html"])
    assert (out["hidden"]["in-driver"], out["hidden"]["in-yours"]) == (True, False)


@needs_node
def test_the_driver_panel_links_only_to_dashboard_pages(tmp_path: Path, driver: dict) -> None:
    hrefs = set(re.findall(r'href="([^"]*)"', _drawn(tmp_path, driver)["html"]["in-driver"]))
    assert hrefs == {"backlog.html", f"{FLOOR_PAGE}#fl-ci"}


def test_each_cause_has_non_empty_why_and_expected_need() -> None:
    for cause in inbox.CAUSES:
        assert cause.why.strip() and cause.why.endswith("."), cause.key
    assert {cause.key: cause.need for cause in inbox.CAUSES} == {
        "gate": inbox.MAY_NEED_YOU, "ci": inbox.NO_CALL, "cap": inbox.MAY_NEED_YOU, "intake": inbox.MAY_NEED_YOU}


@needs_node
def test_each_table_cause_says_why_it_matters_and_what_it_needs(tmp_path: Path, driver: dict) -> None:
    groups = {g["key"]: g for g in _causes(_drawn(tmp_path, driver)["html"]["in-driver"])}
    for cause in inbox.CAUSES:
        group = groups[cause.key]
        assert group["chips"] == [(cause.need.tone, cause.need.label)], cause.key
        assert list(group["facts"]) == ["what happened", "why it matters", "who has it"], cause.key
        assert group["facts"]["why it matters"] == [cause.why], cause.key
    assert groups["ci"]["chips"] == [("calm", "no call from you")]
    assert groups["gate"]["chips"] == [("wait", "may need you")]


@needs_node
def test_who_has_it_names_the_claimer_and_time_or_not_picked_up_yet(tmp_path: Path, driver: dict) -> None:
    who = {g["key"]: g["facts"]["who has it"] for g in _causes(_drawn(tmp_path, driver)["html"]["in-driver"])}
    assert who == {
        "gate": ["not picked up yet"],
        "ci": ["app#304 · picked up by orchestrator@pc, Dec 1, 9:05 AM ET · asked for a CI rerun",
               "1 not picked up yet"],
        "cap": ["not picked up yet"],
        "intake": ["not picked up yet"],
        "slow-cycle": ["not picked up yet"],
    }


@needs_node
def test_who_has_it_lists_a_ticket_once_and_drops_what_the_wake_lacks(tmp_path: Path, driver: dict) -> None:
    claimed = driver["driver_inbox"][3]
    bare = dict(claimed, ticket_id="310", source="#310", pr="310",
                wake=dict(claimed["wake"], claimed_at=None, result=None, finished_at=None, pull_state="claimed"))
    flags = [claimed, dict(claimed, detail="again"), bare]
    who = _causes(_drawn(tmp_path, _with_flags(driver, flags))["html"]["in-driver"])[0]["facts"]["who has it"]
    assert who == ["app#304 · picked up by orchestrator@pc, Dec 1, 9:05 AM ET · asked for a CI rerun",
                   "app#310 · picked up by orchestrator@pc"]


@needs_node
def test_a_reason_with_no_table_entry_shows_its_code_and_detail_only(tmp_path: Path, driver: dict) -> None:
    groups = _causes(_drawn(tmp_path, driver)["html"]["in-driver"])
    other = [g for g in groups if g["key"] == "slow-cycle"]
    assert [(g["title"], g["what"], g["chips"], g["links"]) for g in other] == [
        ("slow-cycle", ["app#309 · poll cycle took 412 s"], [], [])]
    assert list(other[0]["facts"]) == ["what happened", "who has it"]
    section = re.search(r'<section class="in-cause" data-cause="slow-cycle".*?</section>',
                        _drawn(tmp_path, driver)["html"]["in-driver"], flags=re.S).group(0)
    for cause in inbox.CAUSES:
        assert cause.why not in htmllib.unescape(section)
        assert cause.need.label not in section


HOSTILE_CLAIMER = '<img src=x onerror="claim()">'
HOSTILE_RESULT = "</span></div><script>result()</script>"
HOSTILE_DETAIL = "<b>bold</b> & \"quoted\" 'it'"


@needs_node
@pytest.mark.parametrize("reason", ["ci-silent", "<i>made-up</i>"])
def test_hostile_claimer_result_and_detail_render_as_text(tmp_path: Path, driver: dict, reason: str) -> None:
    flag = dict(driver["driver_inbox"][3], reason=reason, detail=HOSTILE_DETAIL,
                wake=dict(driver["driver_inbox"][3]["wake"], claimed_by=HOSTILE_CLAIMER, result=HOSTILE_RESULT))
    panel = _drawn(tmp_path, _with_flags(driver, [flag]))["html"]["in-driver"]
    assert "<img" not in panel and "<script" not in panel and "<b>" not in panel and "<i>" not in panel
    group = _causes(panel)[0]
    assert group["what"] == [f"app#304 · {HOSTILE_DETAIL}"]
    assert group["facts"]["who has it"] == [
        f"app#304 · picked up by {HOSTILE_CLAIMER}, Dec 1, 9:05 AM ET · {HOSTILE_RESULT}"]


def _flag(ticket_id: str, reason: str, detail: str, owner: dict | None = None) -> dict:
    flag = {"repo": "acme/app", "ticket_id": ticket_id, "source": f"#{ticket_id}", "pr": ticket_id,
            "reason": reason, "detail": detail, "wake": None}
    if owner is not None:
        flag["owner"] = owner
    return flag


def _pulse_inner(html: str) -> str:
    outer = _section(html, "mc-pulse")
    assert outer.startswith("<nav") and outer.endswith("</nav>")
    return outer[outer.index(">") + 1:-len("</nav>")]


PASS_URL = "/api/settings"
NOTE_BAR = ["data-note", "bar"]
LET_DRIVER = "Let the driver decide"


def _with_settings(snapshot: dict, result: dict) -> dict:
    fresh = _bumped(snapshot)
    settings = dict(fresh.get("settings") or {})
    settings["results"] = [*(settings.get("results") or ()), result]
    fresh["settings"] = settings
    return fresh


def _owner_pass(request_id: str, result: str, error: str | None) -> dict:
    return {"id": request_id, "target": "owner", "field": "pass", "result": result,
            "previous": "approver", "new": "driver", "error": error}


def _pass_body(why: str, comment_id: str | None, note: str) -> dict:
    return {"target": "owner", "op": "pass", "repo": "acme/app", "ticket_id": "W-1", "subject": "wait",
            "expect": {"state": "waiting-max", "why": why, "comment_id": comment_id}, "note": note}


@needs_node
def test_let_the_driver_decide_posts_pass_and_shows_queued_then_applied(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    question = _waiting(template, "question", comment_id="C1", actions=("answer", "close"))
    snapshot = _with_flags(_with_rows(seeded, [question]), [])
    request_id = "pass-q"
    applied = _with_settings(snapshot, _owner_pass(request_id, "applied", None))
    handed = _bumped(applied)
    handed["tickets"][0]["owner"] = {"who": "driver", "note": "hold the merge"}
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
        ["in-owners", "in-list", "in-card", "in-driver"],
        [["settle", None], PICK, ["settle", None], ["focus", NOTE_BAR], ["type", "hold the merge"],
         ["double", LET_DRIVER], ["settle", None], ["snap", ["in-card"]], ["poll", applied], ["settle", None],
         ["snap", ["in-list", "in-card"]], ["force", LET_DRIVER], ["poll", handed], ["settle", None], DRIVER_TAB],
        evals=SESSION | _ask(QUESTION) | {PASS_URL: {"status": 202, "body": {"id": request_id}}})
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": _pass_body("question", "C1", "hold the merge")}]
    queued, shown = [step["snap"] for step in out["steps"] if "snap" in step]
    assert f'class="in-pass-out ok" role="status">{QUEUED}</p>' in queued["in-card"]
    assert 'data-pass="note"' not in queued["in-card"]
    assert 'class="in-pass-out ok" role="status">applied</p>' in shown["in-card"]
    assert QUEUED not in shown["in-card"]
    assert 'data-key="acme/app#W-1"' in shown["in-list"]
    assert {"force": LET_DRIVER, "disabled": True} in out["steps"]
    assert "title question" in out["html"]["in-card"] and LET_DRIVER not in out["html"]["in-card"]
    assert 'data-key="acme/app#W-1"' not in out["html"]["in-list"]
    driver = out["html"]["in-driver"]
    assert 'data-key="acme/app#W-1"' in driver and "hold the merge" in driver
    stuck = _waiting(template, "stuck", comment_id=None, actions=("retry", "close"))
    stuck_snapshot = _with_flags(_with_rows(seeded, [stuck]), [])
    refused_id = "pass-s"
    refused = _with_settings(stuck_snapshot, _owner_pass(refused_id, "refused", "already-passed"))
    refused_out = run_harness(
        tmp_path / "stuck", INBOX_HARNESS, render_static_assets(stuck_snapshot)["app.js"], stuck_snapshot, "inbox",
        ["in-list", "in-card"],
        [["settle", None], PICK, ["settle", None], ["double", LET_DRIVER], ["settle", None], ["poll", refused],
         ["settle", None]],
        evals=SESSION | {PASS_URL: {"status": 202, "body": {"id": refused_id}}})
    refused_posts = [post for post in refused_out["posts"] if post["url"] == PASS_URL]
    assert refused_posts == [{"url": PASS_URL, "body": _pass_body("stuck", None, "")}]
    assert 'class="in-pass-out bad" role="status">refused: already-passed</p>' in refused_out["html"]["in-card"]
    assert QUEUED not in refused_out["html"]["in-card"]
    assert 'data-key="acme/app#W-1"' in refused_out["html"]["in-list"]


def _question_pass(tmp_path: Path, seeded: dict, steps: list, reply: dict) -> dict:
    question = _waiting(seeded["tickets"][0], "question", comment_id="C1", actions=("answer", "close"))
    snapshot = _with_flags(_with_rows(seeded, [question]), [])
    return run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", ["in-list", "in-card"],
        [["settle", None], PICK, ["settle", None], *steps],
        evals=SESSION | _ask(QUESTION) | {PASS_URL: reply})


@needs_node
@pytest.mark.parametrize("note", ["", "hold the merge"])
def test_let_the_driver_decide_sends_the_bar_text_and_clears_it_once_queued(
        tmp_path: Path, seeded: dict, note: str) -> None:
    typing = [["focus", NOTE_BAR], ["type", note]] if note else []
    out = _question_pass(tmp_path, seeded, [
        *typing, ["button", LET_DRIVER], ["settle", None], ["focus", NOTE_BAR], ["value", None]],
        {"status": 202, "body": {"id": "pass-q"}})
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": _pass_body("question", "C1", note)}]
    assert [step["value"] for step in out["steps"] if "value" in step] == [""]
    card = out["html"]["in-card"]
    assert QUEUED_LINE in card
    assert 'data-pass="note"' not in card and "in-pass-note" not in card
    assert len(re.findall(r'<input\b[^>]*data-note="bar"[^>]*>', card)) == 1


@needs_node
def test_a_failed_pass_keeps_the_bar_text(tmp_path: Path, seeded: dict) -> None:
    out = _question_pass(tmp_path, seeded, [
        ["focus", NOTE_BAR], ["type", "hold the merge"], ["button", LET_DRIVER], ["settle", None],
        ["focus", NOTE_BAR], ["value", None]],
        {"status": 502, "body": {"error": "github"}})
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": _pass_body("question", "C1", "hold the merge")}]
    assert 'class="in-pass-out bad" role="status">error: github</p>' in out["html"]["in-card"]
    assert [step["value"] for step in out["steps"] if "value" in step] == ["hold the merge"]


@needs_node
def test_an_over_limit_bar_note_is_refused_on_the_pass_row_and_not_posted(tmp_path: Path, seeded: dict) -> None:
    out = _question_pass(tmp_path, seeded, [
        ["focus", NOTE_BAR], ["type", "x" * (NOTE_LIMIT + 1)], ["button", LET_DRIVER], ["settle", None],
        ["snap", ["in-card"]], ["focus", NOTE_BAR], ["value", None],
        ["type", "\U0001F600" * NOTE_LIMIT], ["button", LET_DRIVER], ["settle", None]],
        {"status": 202, "body": {"id": "pass-q"}})
    refused = next(step["snap"]["in-card"] for step in out["steps"] if "snap" in step)
    assert (f'class="in-pass-out bad" role="status">Your note is {NOTE_LIMIT + 1} characters; '
            f'the limit is {NOTE_LIMIT}. Shorten it, then send again. Nothing was posted.</p>') in refused
    assert [step["value"] for step in out["steps"] if "value" in step] == ["x" * (NOTE_LIMIT + 1)]
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": _pass_body("question", "C1", "\U0001F600" * NOTE_LIMIT)}]
    assert QUEUED_LINE in out["html"]["in-card"]


APPLIED_LINE = 'class="in-pass-out ok" role="status">applied</p>'
QUEUED_LINE = f'class="in-pass-out ok" role="status">{QUEUED}</p>'
PASS_BUTTON = '<button class="in-act-send" type="button">Let the driver decide</button>'


def _driver_owned(snapshot: dict, note: str, result: dict | None = None) -> dict:
    fresh = _bumped(snapshot)
    fresh["tickets"][0]["owner"] = {"who": "driver", "note": note}
    if result is None:
        return fresh
    landed = _with_settings(fresh, result)
    landed["settings"]["results"].insert(0, _owner_pass("other-pass", "refused", "nope"))
    return landed


@needs_node
def test_a_queued_pass_shows_its_result_when_the_row_leaves_yours(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    question = _waiting(template, "question", comment_id="C1", actions=("answer", "close"))
    snapshot = _with_flags(_with_rows(seeded, [question]), [])
    request_id = "pass-q"
    note = "hold the merge"
    together = _driver_owned(snapshot, note, _owner_pass(request_id, "applied", None))
    ids = ["in-owners", "in-list", "in-card", "in-driver"]
    api = SESSION | _ask(QUESTION) | {PASS_URL: {"status": 202, "body": {"id": request_id}}}
    out = run_harness(
        tmp_path / "same", INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", ids,
        [["settle", None], PICK, ["settle", None], ["focus", NOTE_BAR], ["type", note],
         ["button", LET_DRIVER], ["settle", None], ["poll", together], ["settle", None], DRIVER_TAB],
        evals=api)
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": _pass_body("question", "C1", note)}]
    assert "title question" in out["html"]["in-card"] and LET_DRIVER not in out["html"]["in-card"]
    assert 'data-key="acme/app#W-1"' not in out["html"]["in-list"]
    assert out["hidden"]["in-driver"] is False
    driver = out["html"]["in-driver"]
    assert 'data-key="acme/app#W-1"' in driver and note in driver
    assert APPLIED_LINE in driver and QUEUED not in driver
    assert "refused" not in driver and "nope" not in driver
    moved = _driver_owned(snapshot, note)
    landed = _driver_owned(moved, note, _owner_pass(request_id, "applied", None))
    later = run_harness(
        tmp_path / "later", INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", ids,
        [["settle", None], PICK, ["settle", None], ["focus", NOTE_BAR], ["type", note],
         ["button", LET_DRIVER], ["settle", None], ["poll", moved], ["settle", None],
         ["snap", ["in-card", "in-driver"]], ["poll", landed], ["settle", None], DRIVER_TAB],
        evals=api)
    gap = next(step["snap"] for step in later["steps"] if "snap" in step)
    assert gap["in-card"] == EMPTY_CARD
    assert note in gap["in-driver"] and QUEUED_LINE in gap["in-driver"] and APPLIED_LINE not in gap["in-driver"]
    assert "title question" in later["html"]["in-card"] and LET_DRIVER not in later["html"]["in-card"]
    assert 'data-key="acme/app#W-1"' not in later["html"]["in-list"]
    landed_row = later["html"]["in-driver"]
    assert note in landed_row and APPLIED_LINE in landed_row and QUEUED not in landed_row
    assert "refused" not in landed_row and "nope" not in landed_row


@needs_node
def test_a_new_approver_wait_is_passable_after_the_previous_pass(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    question = _waiting(template, "question", comment_id="C1", detail="the first question",
                        actions=("answer", "close"))
    snapshot = _with_flags(_with_rows(seeded, [question]), [])
    renewed = _with_settings(snapshot, _owner_pass("old-pass", "applied", None))
    renewed["tickets"][0]["wait"] = {"why": "question", "comment_id": "C2", "detail": "Ship the second cut?"}
    second_ask = "/api/ask?repo=acme%2Fapp&id=C2"
    second = {"kind": "questions", "questions": [
        {"text": "Ship the second cut?", "options": [], "default": None, "tag": None}]}
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
        ["in-list", "in-card"],
        [["settle", None], PICK, ["settle", None], ["focus", NOTE_BAR], ["type", "hold the merge"],
         ["button", LET_DRIVER], ["settle", None], ["poll", renewed], ["settle", None], ["snap", ["in-card"]],
         ["focus", NOTE_BAR], ["value", None], ["type", "take the second"],
         ["button", LET_DRIVER], ["settle", None]],
        evals=SESSION | _ask(QUESTION) | {second_ask: {"status": 200, "body": {
            "id": "C2", "author": "grok-bot", "created_at": "2026-11-30T10:00:00Z", "url": COMMENT_URL,
            "text": "", "truncated": False, "parsed": second}}, PASS_URL: [
                {"status": 202, "body": {"id": "old-pass"}}, {"status": 202, "body": {"id": "new-pass"}}]})
    card = next(step["snap"]["in-card"] for step in out["steps"] if "snap" in step)
    assert "Ship the second cut?" in card and "Which store?" not in card
    assert "applied" not in card and "hold the merge" not in card
    assert PASS_BUTTON in card
    assert [step["value"] for step in out["steps"] if "value" in step] == [""]
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [
        {"url": PASS_URL, "body": _pass_body("question", "C1", "hold the merge")},
        {"url": PASS_URL, "body": _pass_body("question", "C2", "take the second")}]
    assert QUEUED_LINE in out["html"]["in-card"] and "applied" not in out["html"]["in-card"]


def _epoch(snapshot: dict, epoch: int) -> dict:
    fresh = copy.deepcopy(snapshot)
    fresh["generated_at_epoch"] = epoch
    return fresh


def _pass_audit(db: Path, request_id: str) -> None:
    row = {
        "id": request_id, "actor": "maxharris1", "requested_at": "2026-12-02T20:00:00Z",
        "applied_at": "2026-12-02T20:00:01Z", "device": None, "field": "pass",
        "previous": "approver", "new": "driver", "result": "applied", "error": None,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "owner", "account": None,
    }
    path = db.parent / "settings-audit.jsonl"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


@needs_node
def test_a_returned_wait_with_the_same_public_expect_is_passable(tmp_path: Path) -> None:
    from lib import item_owner
    from tests.test_item_owner import (
        _connect, _init_db, _pass_request, _seed_ticket, _snapshot, _snapshot_wait_expect,
    )

    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "101", state="building", stuck=1, stuck_reason="first stop",
                     stuck_source_comment_id="internal-1")
    first = _snapshot(tmp_path, db)
    expect = _snapshot_wait_expect(tmp_path, db)
    assert expect == {"state": "building", "why": "stuck", "comment_id": None}
    first_pass = item_owner.apply_pass(
        db, _pass_request("first-pass", "101", expect=expect), approver="maxharris1", now=first["generated_at_epoch"])
    assert first_pass.result == "applied", first_pass
    _pass_audit(db, "first-pass")
    driver = _snapshot(tmp_path, db)
    held = next(row for row in driver["tickets"] if row["ticket_id"] == "101")
    assert held["owner"]["who"] == "driver" and held["wait"]["detail"] == "first stop"
    assert [row["result"] for row in driver["settings"]["results"] if row["id"] == "first-pass"] == ["applied"]
    with _connect(db) as connection:
        connection.execute(
            "UPDATE ticket_state SET stuck_reason = ?, stuck_source_comment_id = ? WHERE ticket_id = '101'",
            ("second stop", "internal-2"),
        )
    returned = _snapshot(tmp_path, db)
    again = next(row for row in returned["tickets"] if row["ticket_id"] == "101")
    assert "owner" not in again and again["wait"]["detail"] == "second stop"
    assert _snapshot_wait_expect(tmp_path, db) == expect
    second_pass = item_owner.apply_pass(
        db, _pass_request("second-pass", "101", expect=expect), approver="maxharris1",
        now=first["generated_at_epoch"] + 1)
    assert second_pass.result == "applied", second_pass
    pick = ["click", {"attr": {"data-key": "maxharris1/factory#101"}}]
    epoch = first["generated_at_epoch"]
    out = run_harness(
        tmp_path / "inbox", INBOX_HARNESS, render_static_assets(first)["app.js"], first, "inbox",
        ["in-list", "in-card"],
        [["settle", None], pick, ["settle", None], ["button", LET_DRIVER], ["settle", None],
         ["poll", _epoch(driver, epoch + 2)], ["settle", None],
         ["poll", _epoch(returned, epoch + 4)], ["settle", None], pick, ["settle", None],
         ["snap", ["in-card"]], ["button", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: [
            {"status": 202, "body": {"id": "first-pass"}}, {"status": 202, "body": {"id": "second-pass"}}]})
    card = next(step["snap"]["in-card"] for step in out["steps"] if "snap" in step)
    assert "second stop" in card and "first stop" not in card
    assert "applied" not in card and PASS_BUTTON in card
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [
        {"url": PASS_URL, "body": {
            "target": "owner", "op": "pass", "repo": "maxharris1/factory", "ticket_id": "101",
            "subject": "wait", "expect": expect, "note": ""}},
        {"url": PASS_URL, "body": {
            "target": "owner", "op": "pass", "repo": "maxharris1/factory", "ticket_id": "101",
            "subject": "wait", "expect": expect, "note": ""}},
    ]


@needs_node
def test_a_returned_wait_is_passable_when_the_driver_snapshot_is_missed(tmp_path: Path) -> None:
    from lib import item_owner
    from tests.test_item_owner import (
        _connect, _init_db, _pass_request, _seed_ticket, _snapshot, _snapshot_wait_expect,
    )

    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "101", state="building", stuck=1, stuck_reason="first stop",
                     stuck_source_comment_id="internal-1")
    first = _snapshot(tmp_path, db)
    expect = _snapshot_wait_expect(tmp_path, db)
    assert expect == {"state": "building", "why": "stuck", "comment_id": None}
    first_pass = item_owner.apply_pass(
        db, _pass_request("first-pass", "101", expect=expect), approver="maxharris1", now=first["generated_at_epoch"])
    assert first_pass.result == "applied", first_pass
    _pass_audit(db, "first-pass")
    with _connect(db) as connection:
        connection.execute(
            "UPDATE ticket_state SET stuck_reason = ?, stuck_source_comment_id = ? WHERE ticket_id = '101'",
            ("second stop", "internal-2"),
        )
    returned = _snapshot(tmp_path, db)
    again = next(row for row in returned["tickets"] if row["ticket_id"] == "101")
    assert "owner" not in again and again["wait"]["detail"] == "second stop"
    assert _snapshot_wait_expect(tmp_path, db) == expect
    assert [row["result"] for row in returned["settings"]["results"] if row["id"] == "first-pass"] == ["applied"]
    second_pass = item_owner.apply_pass(
        db, _pass_request("second-pass", "101", expect=expect), approver="maxharris1",
        now=first["generated_at_epoch"] + 1)
    assert second_pass.result == "applied", second_pass
    pick = ["click", {"attr": {"data-key": "maxharris1/factory#101"}}]
    epoch = first["generated_at_epoch"]
    out = run_harness(
        tmp_path / "inbox", INBOX_HARNESS, render_static_assets(first)["app.js"], first, "inbox",
        ["in-list", "in-card"],
        [["settle", None], pick, ["settle", None], ["button", LET_DRIVER], ["settle", None],
         ["poll", _epoch(returned, epoch + 2)], ["settle", None], pick, ["settle", None],
         ["snap", ["in-card"]], ["force", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: [
            {"status": 202, "body": {"id": "first-pass"}}, {"status": 202, "body": {"id": "second-pass"}}]})
    card = next(step["snap"]["in-card"] for step in out["steps"] if "snap" in step)
    assert "second stop" in card and "first stop" not in card
    assert "applied" not in card and PASS_BUTTON in card
    assert {"force": LET_DRIVER, "disabled": False} in out["steps"]
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [
        {"url": PASS_URL, "body": {
            "target": "owner", "op": "pass", "repo": "maxharris1/factory", "ticket_id": "101",
            "subject": "wait", "expect": expect, "note": ""}},
        {"url": PASS_URL, "body": {
            "target": "owner", "op": "pass", "repo": "maxharris1/factory", "ticket_id": "101",
            "subject": "wait", "expect": expect, "note": ""}},
    ]


REFUSED_CHANGED = 'class="in-pass-out bad" role="status">refused: changed</p>'


@needs_node
def test_a_queued_pass_shows_its_refusal_when_the_wait_changes_before_apply(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from lib.dashboard import collect_snapshot
    from lib.settings_apply import AUDIT_NAME
    from tests.test_settings_apply import NOW, Box, _owner_db

    db = _owner_db(tmp_path)
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = '123' WHERE ticket_id = '42'")
    opened = collect_snapshot(db, log, now=NOW)
    ticket, = opened["tickets"]
    assert ticket["wait"] == {"why": "question", "comment_id": "123", "detail": None}
    note = "hold the merge"
    request_id = "request-0001-abcdefghij"
    pick = ["click", {"attr": {"data-key": "maxharris1/factory#42"}}]
    asks = {
        "/api/ask?repo=maxharris1%2Ffactory&id=123": {"status": 200, "body": {
            "id": "123", "author": "grok-bot", "created_at": "2026-11-30T10:00:00Z",
            "url": "https://github.com/maxharris1/factory/pull/42#issuecomment-123",
            "text": "", "truncated": False, "parsed": QUESTION}},
        "/api/ask?repo=maxharris1%2Ffactory&id=124": {"status": 200, "body": {
            "id": "124", "author": "grok-bot", "created_at": "2026-11-30T10:05:00Z",
            "url": "https://github.com/maxharris1/factory/pull/42#issuecomment-124",
            "text": "", "truncated": False, "parsed": QUESTION}},
    }
    api = SESSION | asks | {PASS_URL: {"status": 202, "body": {"id": request_id}}}
    script = render_static_assets(opened)["app.js"]
    captured = run_harness(
        tmp_path / "capture", INBOX_HARNESS, script, opened, "inbox", ["in-list", "in-card"],
        [["settle", None], pick, ["settle", None], ["focus", NOTE_BAR], ["type", note],
         ["button", LET_DRIVER], ["settle", None], ["snap", ["in-card"]]],
        evals=api)
    queued = next(step["snap"]["in-card"] for step in captured["steps"] if "snap" in step)
    assert QUEUED_LINE in queued
    post, = [post for post in captured["posts"] if post["url"] == PASS_URL]
    box = Box(tmp_path, db=db)
    payload = dict(post["body"], id=request_id, actor="maxharris1", requested_at="2026-11-17T10:00:00Z")
    spool = box.spool / f"{request_id}.json"
    spool.write_text(json.dumps(payload), encoding="utf-8")
    spool.chmod(0o644)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = '124' WHERE ticket_id = '42'")
    entry, = box.run()
    assert (entry.result, entry.error) == ("refused", "changed")
    (db.parent / "settings-audit.jsonl").write_bytes((box.state / AUDIT_NAME).read_bytes())
    changed = collect_snapshot(db, log, now=NOW)
    moved, = changed["tickets"]
    assert moved["wait"]["comment_id"] == "124"
    assert [row for row in changed["settings"]["results"] if row["id"] == request_id][0]["result"] == "refused"
    shown = run_harness(
        tmp_path / "show", INBOX_HARNESS, script, opened, "inbox", ["in-list", "in-card"],
        [["settle", None], pick, ["settle", None], ["focus", NOTE_BAR], ["type", note],
         ["button", LET_DRIVER], ["settle", None], ["poll", _epoch(changed, opened["generated_at_epoch"] + 2)],
         ["settle", None], ["snap", ["in-card"]], ["button", LET_DRIVER], ["settle", None]],
        evals=SESSION | asks | {PASS_URL: [
            {"status": 202, "body": {"id": request_id}}, {"status": 202, "body": {"id": "request-0002-abcdefghij"}}]})
    card = next(step["snap"]["in-card"] for step in shown["steps"] if "snap" in step)
    assert REFUSED_CHANGED in card and PASS_BUTTON in card
    posts = [post for post in shown["posts"] if post["url"] == PASS_URL]
    assert [body["expect"]["comment_id"] for body in (item["body"] for item in posts)] == ["123", "124"]
    assert posts[0]["body"]["note"] == note


def _publish_audit(db: Path, box) -> None:
    from lib.settings_apply import AUDIT_NAME

    (db.parent / "settings-audit.jsonl").write_bytes((box.state / AUDIT_NAME).read_bytes())


def _question_change_snapshots(tmp_path: Path):
    import sqlite3
    from contextlib import closing

    from lib.dashboard import collect_snapshot
    from tests.test_settings_apply import NOW, Box, _owner_db

    db = _owner_db(tmp_path)
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = '123' WHERE ticket_id = '42'")
    opened = collect_snapshot(db, log, now=NOW)
    ticket, = opened["tickets"]
    assert ticket["wait"] == {"why": "question", "comment_id": "123", "detail": None}
    note = "hold the merge"
    request_id = "request-0001-abcdefghij"
    pick = ["click", {"attr": {"data-key": "maxharris1/factory#42"}}]
    asks = {
        "/api/ask?repo=maxharris1%2Ffactory&id=123": {"status": 200, "body": {
            "id": "123", "author": "grok-bot", "created_at": "2026-11-30T10:00:00Z",
            "url": "https://github.com/maxharris1/factory/pull/42#issuecomment-123",
            "text": "", "truncated": False, "parsed": QUESTION}},
        "/api/ask?repo=maxharris1%2Ffactory&id=124": {"status": 200, "body": {
            "id": "124", "author": "grok-bot", "created_at": "2026-11-30T10:05:00Z",
            "url": "https://github.com/maxharris1/factory/pull/42#issuecomment-124",
            "text": "", "truncated": False, "parsed": QUESTION}},
    }
    script = render_static_assets(opened)["app.js"]
    captured = run_harness(
        tmp_path / "capture", INBOX_HARNESS, script, opened, "inbox", ["in-list", "in-card"],
        [["settle", None], pick, ["settle", None], ["focus", NOTE_BAR], ["type", note],
         ["button", LET_DRIVER], ["settle", None], ["snap", ["in-card"]]],
        evals=SESSION | asks | {PASS_URL: {"status": 202, "body": {"id": request_id}}})
    assert QUEUED_LINE in next(step["snap"]["in-card"] for step in captured["steps"] if "snap" in step)
    post, = [post for post in captured["posts"] if post["url"] == PASS_URL]
    box = Box(tmp_path, db=db)
    payload = dict(post["body"], id=request_id, actor="maxharris1", requested_at="2026-11-17T10:00:00Z")
    spool = box.spool / f"{request_id}.json"
    spool.write_text(json.dumps(payload), encoding="utf-8")
    spool.chmod(0o644)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'building', paused_question_id = NULL "
            "WHERE ticket_id = '42'")
    building = collect_snapshot(db, log, now=NOW)
    gone, = building["tickets"]
    assert gone.get("wait") is None
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'waiting-max', paused_question_id = '124' "
            "WHERE ticket_id = '42'")
    ahead = collect_snapshot(db, log, now=NOW)
    moved, = ahead["tickets"]
    assert moved["wait"]["comment_id"] == "124"
    assert [row for row in ahead["settings"]["results"] if row["id"] == request_id] == []
    return {
        "db": db, "log": log, "box": box, "opened": opened, "script": script, "asks": asks,
        "pick": pick, "note": note, "request_id": request_id, "post": post, "building": building,
        "ahead": ahead,
    }


@needs_node
def test_a_queued_pass_shows_its_refusal_when_a_poll_omits_the_wait(tmp_path: Path) -> None:
    world = _question_change_snapshots(tmp_path)
    box, db, log = world["box"], world["db"], world["log"]
    entry, = box.run()
    assert (entry.result, entry.error) == ("refused", "changed")
    _publish_audit(db, box)
    from lib.dashboard import collect_snapshot
    from tests.test_settings_apply import NOW

    refused = collect_snapshot(db, log, now=NOW)
    assert [row for row in refused["settings"]["results"] if row["id"] == world["request_id"]][0]["result"] == "refused"
    opened = world["opened"]
    epoch = opened["generated_at_epoch"]
    shown = run_harness(
        tmp_path / "gap", INBOX_HARNESS, world["script"], opened, "inbox", ["in-list", "in-card"],
        [["settle", None], world["pick"], ["settle", None], ["focus", NOTE_BAR],
         ["type", world["note"]], ["button", LET_DRIVER], ["settle", None],
         ["poll", _epoch(world["building"], epoch + 2)], ["settle", None],
         ["poll", _epoch(world["ahead"], epoch + 4)], ["settle", None], world["pick"], ["settle", None],
         ["poll", _epoch(refused, epoch + 6)], ["settle", None], ["snap", ["in-card"]],
         ["poll", _epoch(refused, epoch + 8)], ["settle", None], ["snap", ["in-card"]]],
        evals=SESSION | world["asks"] | {PASS_URL: {"status": 202, "body": {"id": world["request_id"]}}})
    cards = [step["snap"]["in-card"] for step in shown["steps"] if "snap" in step]
    assert len(cards) == 2
    assert all(REFUSED_CHANGED in card and PASS_BUTTON in card for card in cards)
    posts = [post for post in shown["posts"] if post["url"] == PASS_URL]
    assert len(posts) == 1 and posts[0]["body"]["expect"]["comment_id"] == "123"


@needs_node
def test_a_queued_pass_shows_its_refusal_beside_the_next_pass(tmp_path: Path) -> None:
    world = _question_change_snapshots(tmp_path)
    box, db, log = world["box"], world["db"], world["log"]
    ahead = world["ahead"]
    moved, = ahead["tickets"]
    second_id = "request-0002-abcdefghij"
    second = {
        "id": second_id, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:01Z",
        "target": "owner", "op": "pass", "repo": moved["repo"], "ticket_id": moved["ticket_id"],
        "subject": "wait", "expect": {
            "state": moved["state"], "why": moved["wait"]["why"], "comment_id": moved["wait"]["comment_id"]},
        "note": "",
    }
    entry, = box.run()
    assert (entry.result, entry.error) == ("refused", "changed")
    _publish_audit(db, box)
    from lib.dashboard import collect_snapshot
    from tests.test_settings_apply import NOW

    refused = collect_snapshot(db, log, now=NOW)
    spool = box.spool / f"{second_id}.json"
    spool.write_text(json.dumps(second), encoding="utf-8")
    spool.chmod(0o644)
    applied_entry, = box.run()
    assert applied_entry.result == "applied", applied_entry
    _publish_audit(db, box)
    landed = collect_snapshot(db, log, now=NOW)
    driver, = landed["tickets"]
    assert driver["owner"]["who"] == "driver"
    assert [row["result"] for row in landed["settings"]["results"] if row["id"] == second_id] == ["applied"]
    opened = world["opened"]
    epoch = opened["generated_at_epoch"]
    shown = run_harness(
        tmp_path / "beside", INBOX_HARNESS, world["script"], opened, "inbox",
        ["in-owners", "in-list", "in-card", "in-driver"],
        [["settle", None], world["pick"], ["settle", None], ["focus", NOTE_BAR],
         ["type", world["note"]], ["button", LET_DRIVER], ["settle", None],
         ["poll", _epoch(ahead, epoch + 2)], ["settle", None],
         ["button", LET_DRIVER], ["settle", None],
         ["poll", _epoch(refused, epoch + 4)], ["settle", None], ["snap", ["in-card"]],
         ["poll", _epoch(landed, epoch + 6)], ["settle", None], DRIVER_TAB],
        evals=SESSION | world["asks"] | {PASS_URL: [
            {"status": 202, "body": {"id": world["request_id"]}},
            {"status": 202, "body": {"id": second_id}}]})
    card = next(step["snap"]["in-card"] for step in shown["steps"] if "snap" in step)
    assert REFUSED_CHANGED in card and QUEUED_LINE in card
    posts = [post for post in shown["posts"] if post["url"] == PASS_URL]
    assert [body["expect"]["comment_id"] for body in (item["body"] for item in posts)] == ["123", "124"]
    driver_row = shown["html"]["in-driver"]
    assert APPLIED_LINE in driver_row and REFUSED_CHANGED in driver_row and QUEUED not in driver_row


@needs_node
def test_a_driver_owned_wait_leaves_the_list_and_shows_on_the_driver_tab(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    plain = _row(template, "1", "question", age=10, title="stays with you")
    noted = dict(_row(template, "2", "question", age=500, title="with a note"),
                 owner={"who": "driver", "note": "hold the merge"})
    blank = dict(_row(template, "3", "stuck", age=200, title="empty note"), owner={"who": "driver", "note": ""})
    bare = dict(_row(template, "4", "unsat", age=50, title="missing note"), owner={"who": "driver"})
    snapshot = _with_flags(_with_rows(seeded, [plain, noted, blank, bare]), [])
    html = render_pages(snapshot)["inbox.html"]
    assert _groups(html) == [("A question for you", "1", ["acme/app#1"])]
    assert "hold the merge" not in _list(html) and "no note" not in _list(html)
    assert '<section class="in-driver" id="in-driver" aria-label="The driver&#x27;s flags" hidden></section>' in html
    out = _drawn(tmp_path, snapshot)
    assert out["html"]["in-list"] == _list(html)
    panel = out["html"]["in-driver"]
    assert (out["hidden"]["in-driver"], out["hidden"]["in-yours"]) == (False, True)
    assert panel.index("The driver owns these 3.") < panel.index('<h2 class="in-pass">Passed to the driver by you</h2>')
    body = panel.split('<h2 class="in-pass">Passed to the driver by you</h2>', 1)[1]
    assert re.findall(r'data-key="([^"]*)"', body) == ["acme/app#2", "acme/app#3", "acme/app#4"]
    assert "hold the merge" in body and body.count("no note") == 2
    assert "href=" not in body and "<a " not in body


@needs_node
def test_an_approver_owned_flag_leaves_the_driver_groups_and_shows_on_yours(tmp_path: Path, empty: dict) -> None:
    approver = _flag("1", "ci-silent", "approver side", {"who": "approver"})
    plain = _flag("2", "ci-silent", "still with the driver")
    snapshot = _with_flags(empty, [approver, plain])
    assert "in-yours-flags" not in render_pages(snapshot)["inbox.html"]
    out = _script(tmp_path, snapshot, ["in-yours", "in-driver", "in-list"])
    assert "approver side" not in out["text"]["in-driver"] and "approver side" not in out["text"]["in-list"]
    assert "still with the driver" in out["text"]["in-driver"]
    assert '<h2 class="in-cause-title">CI never started on a pushed head</h2>' in out["html"]["in-driver"]
    assert "still with the driver" not in out["text"]["in-yours"]
    flags = out["html"]["in-yours"]
    assert 'id="in-yours-flags"' in flags
    assert '<h2 class="in-cause-title">CI never started on a pushed head</h2>' in flags
    assert "approver side" in flags
    later = _with_flags(snapshot, [plain])
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + 2
    gone = _script(tmp_path, snapshot, ["in-yours", "in-driver", "in-list"], [["poll", later]])
    assert 'id="in-yours-flags"' not in gone["html"]["in-yours"]
    assert "approver side" not in gone["text"]["in-yours"]
    assert "still with the driver" in gone["text"]["in-driver"]


@needs_node
def test_an_approver_flag_with_no_waits_does_not_say_nothing_is_waiting(tmp_path: Path, empty: dict) -> None:
    snapshot = _with_flags(empty, [_flag("1", "ci-silent", "approver side", {"who": "approver"})])
    html = render_pages(snapshot)["inbox.html"]
    listed = _list(html)
    assert listed == '<p class="empty">No decision is waiting on you.</p>'
    assert "Nothing is waiting on you." not in listed
    cells = {key: count for key, count, _, _ in _cells(_owners(html))}
    assert (cells["yours"], cells["driver"]) == ("1", "0")
    out = _script(tmp_path, snapshot, ["in-list", "in-yours", "in-driver"])
    assert out["html"]["in-list"] == listed
    yours = out["html"]["in-yours"]
    assert "CI never started on a pushed head" in yours
    assert "approver side" in yours and "no call from you" in yours
    assert out["html"]["in-driver"] == ""
    assert "The driver owns these" not in out["text"]["in-driver"]
    assert "grouped by cause" not in out["text"]["in-driver"]
    assert "Nothing is flagged" not in out["text"]["in-driver"]


@needs_node
def test_the_owner_cells_nav_and_pulse_follow_the_owner(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    missing = _row(template, "10", "question", age=10, title="no owner")
    approver = dict(_row(template, "11", "unsat", age=20, title="approver wait"), owner={"who": "approver"})
    driver = dict(_row(template, "12", "stuck", age=30, title="driver wait"), owner={"who": "driver", "note": "passed"})
    snapshot = _with_rows(seeded, [missing, approver, driver])
    snapshot["driver_inbox"] = [
        _flag("21", "ci-silent", "approver flag", {"who": "approver"}),
        _flag("22", "critical-path-blocker", "driver flag", {"who": "driver"}),
        _flag("23", "intake-refused", "flag with no owner"),
    ]
    snapshot["attention"] = dict(snapshot.get("attention") or {}, driver={"more": 4})
    snapshot["feeder"] = _feeder([
        {"repo": "acme/app", "issue": "1", "state": "waiting-blocked", "blocked_by": []},
        {"repo": "acme/app", "issue": "2", "state": "waiting-blocked", "blocked_by": []},
        {"repo": "acme/app", "issue": "3", "state": "fed", "blocked_by": []},
    ])
    snapshot["health"] = dict(snapshot["health"], known=True, components=[
        machine_test._row("waiter", "down"), machine_test._row("relay", "down", configured=False),
        machine_test._row("poller", "up")])
    html = render_pages(snapshot)["inbox.html"]
    assert [key for _, _, keys in _groups(html) for key in keys] == ["acme/app#10", "acme/app#11"]
    assert _cells(_owners(html)) == [
        ("yours", "3", "Yours", "a call only you can make"),
        ("driver", "7", "The driver's", "flagged for the driver"),
        ("another", "2", "On another ticket", "see what each one waits for →"),
        ("machine", "1", "The machine", "out of reach: fix it there →"),
    ]
    pulse = mc_shell.pulse_model(snapshot)
    assert (pulse.you, pulse.driver, pulse.down) == (3, 7, 1)
    assert re.search(r'id="mc-inbox-n" aria-hidden="true">3</span>', html)
    assert re.search(r'id="mc-tab-inbox-n" aria-hidden="true">3</b>', html)
    assert 'data-metric="you"' in html and ">you <b>3</b>" in html
    assert 'data-metric="driver">driver <b>7</b>' in html
    ids = ["in-owners", "in-list", "mc-inbox-n", "mc-inbox-say", "mc-tab-inbox-n", "mc-tab-inbox-say", "mc-pulse"]
    out = _script(tmp_path, snapshot, ids)
    assert out["html"]["in-owners"] == _owners(html)
    assert out["html"]["in-list"] == _list(html)
    assert out["text"]["mc-inbox-n"] == out["text"]["mc-tab-inbox-n"] == "3"
    assert out["html"]["mc-pulse"] == _pulse_inner(html)
    blind = copy.deepcopy(snapshot)
    blind.pop("driver_inbox")
    blind_html = render_pages(blind)["inbox.html"]
    assert [key for _, _, keys in _groups(blind_html) for key in keys] == ["acme/app#10", "acme/app#11"]
    assert _cells(_owners(blind_html))[0] == ("yours", "2", "Yours", "a call only you can make")
    assert _cells(_owners(blind_html))[1] == ("driver", "unknown", "The driver's", "flagged for the driver")
    assert mc_shell.pulse_model(blind).you == 2 and mc_shell.pulse_model(blind).driver is None
    assert 'data-metric="driver"' not in _pulse_inner(blind_html)
    assert ">you <b>2</b>" in blind_html
    blind_out = _script(tmp_path, blind, ids)
    assert blind_out["html"]["in-owners"] == _owners(blind_html)
    assert blind_out["text"]["mc-inbox-n"] == blind_out["text"]["mc-tab-inbox-n"] == "2"
    assert blind_out["html"]["mc-pulse"] == _pulse_inner(blind_html)
    assert "driver" not in blind_out["text"]["mc-pulse"]
    pane = _drawn(tmp_path, blind)["html"]["in-driver"]
    assert pane.index('<h2 class="in-pass">Passed to the driver by you</h2>') < pane.index(
        "The snapshot does not publish the driver")
    assert "href=" not in pane.split('<h2 class="in-pass">', 1)[1].split("<p", 1)[0]


GIVE_NOTE = "the driver can feed it"
TAKE_GATE = ["click", {"attr": {"data-take": "cause 0"}}]
REFUSED_LINE = 'class="in-pass-out bad" role="status">refused: not-driver</p>'


def _gate_flags(snapshot: dict, take_owner: dict | None = None) -> dict:
    return _with_flags(snapshot, [
        _flag("301", "critical-path-blocker", "gates three", take_owner),
        _flag("302", "critical-path-blocker", "gates two", take_owner or {"who": "driver"}),
        _flag("303", "critical-path-blocker", "already yours", {"who": "approver"}),
        _flag("304", "ci-silent", "no check run"),
    ])


def _flag_item(ticket_id: str, reason: str) -> dict:
    return {"repo": "acme/app", "ticket_id": ticket_id, "subject": f"flag:{reason}", "expect": None}


def _owner_take(request_id: str, result: str, error: str | None) -> dict:
    return {"id": request_id, "target": "owner", "field": "take", "result": result, "error": error}


def _section_of(panel: str, key: str) -> str | None:
    found = re.search(rf'<section class="in-cause" data-cause="{key}".*?</section>', panel, flags=re.S)
    return found.group(0) if found else None


def _take_button(panel: str) -> str:
    return re.search(r'<button class="in-act-send" type="button" data-take="cause 0"[^>]*>Take it</button>',
                     panel).group(0)


@needs_node
def test_take_it_posts_one_take_for_the_driver_flags_in_the_group(tmp_path: Path, empty: dict) -> None:
    snapshot = _gate_flags(empty)
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                      ["in-owners", "in-list", "in-yours", "in-driver"],
                      [["settle", None], DRIVER_TAB, TAKE_GATE, TAKE_GATE, ["settle", None]],
                      evals=SESSION | {PASS_URL: {"status": 202, "body": {"id": "take-1"}}})
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": {"target": "owner", "op": "take", "items": [
        _flag_item("301", "critical-path-blocker"), _flag_item("302", "critical-path-blocker")]}}]
    assert "data-take" in _section_of(out["html"]["in-driver"], "ci")
    assert "Take it" not in out["text"]["in-yours"]


@needs_node
def test_take_it_shows_queued_then_applied_and_the_flags_move_to_yours(tmp_path: Path, empty: dict) -> None:
    snapshot = _gate_flags(empty)
    applied = _with_settings(_gate_flags(empty, {"who": "approver"}), _owner_take("take-1", "applied", None))
    applied["generated_at_epoch"] = snapshot["generated_at_epoch"] + 2
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                      ["in-owners", "in-list", "in-yours", "in-driver"],
                      [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None], ["snap", ["in-driver"]],
                       ["poll", applied], ["settle", None]],
                      evals=SESSION | {PASS_URL: {"status": 202, "body": {"id": "take-1"}}})
    queued = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert QUEUED_LINE in _section_of(queued["in-driver"], "gate")
    assert _section_of(out["html"]["in-driver"], "gate") is None
    assert "app#301" not in out["text"]["in-driver"] and "app#302" not in out["text"]["in-driver"]
    yours = _section_of(out["html"]["in-yours"], "gate")
    assert '<h2 class="in-cause-title">A ticket that others wait on is not in the factory</h2>' in yours
    assert "app#301" in yours and "app#302" in yours
    assert APPLIED_LINE in yours and QUEUED not in yours
    refused = _with_settings(snapshot, _owner_take("take-1", "refused", "not-driver"))
    refused["generated_at_epoch"] = snapshot["generated_at_epoch"] + 2
    refused_out = run_harness(
        tmp_path / "refused", INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
        ["in-owners", "in-list", "in-yours", "in-driver"],
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None], ["poll", refused], ["settle", None]],
        evals=SESSION | {PASS_URL: {"status": 202, "body": {"id": "take-1"}}})
    gate = _section_of(refused_out["html"]["in-driver"], "gate")
    assert REFUSED_LINE in gate and QUEUED not in gate
    assert "disabled" not in _take_button(gate)
    assert "app#301" in gate and "app#302" in gate


def _given_flags(snapshot: dict) -> dict:
    return _with_flags(snapshot, [
        _flag("303", "critical-path-blocker", "first yours", {"who": "approver"}),
        _flag("306", "critical-path-blocker", "second yours", {"who": "approver"}),
        _flag("304", "ci-silent", "no check run"),
    ])


def _give_body(ticket_id: str, note: str) -> dict:
    return {"target": "owner", "op": "pass", **_flag_item(ticket_id, "critical-path-blocker"), "note": note}


@needs_node
def test_let_the_driver_decide_on_a_taken_group_posts_one_pass_per_flag(tmp_path: Path, empty: dict) -> None:
    snapshot = _given_flags(empty)
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
        ["in-list", "in-yours", "in-driver"],
        [["settle", None], ["focus", ["data-give", "note"]], ["type", GIVE_NOTE], ["double", LET_DRIVER],
         ["posted", None], ["release", None], ["settle", None], ["force", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: [{"hold": True, "status": 202, "body": {"id": "give-1"}},
                                    {"status": 202, "body": {"id": "give-2"}}]})
    assert {"posted": 1} in out["steps"]
    posts = [post for post in out["posts"] if post["url"] == PASS_URL]
    assert posts == [{"url": PASS_URL, "body": _give_body("303", GIVE_NOTE)},
                     {"url": PASS_URL, "body": _give_body("306", GIVE_NOTE)}]
    gate = _section_of(out["html"]["in-yours"], "gate")
    assert QUEUED_LINE in gate and f'maxlength="{NOTE_LIMIT}"' in gate
    assert {"force": LET_DRIVER, "disabled": True} in out["steps"]
    assert LET_DRIVER not in out["text"]["in-driver"]
    changed = run_harness(
        tmp_path / "changed", INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
        ["in-list", "in-yours", "in-driver"], [["settle", None], ["double", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: [{"status": 409, "body": {"error": "changed"}},
                                    {"status": 202, "body": {"id": "give-2"}}]})
    changed_posts = [post for post in changed["posts"] if post["url"] == PASS_URL]
    assert changed_posts == [{"url": PASS_URL, "body": _give_body("303", "")}]
    error_line = 'class="in-pass-out bad" role="status">error: changed</p>'
    assert error_line in _section_of(changed["html"]["in-yours"], "gate")


YOURS_TAB = ["click", {"attr": {"data-owner": "yours"}}]
INBOX_IDS = ["in-owners", "in-list", "in-yours", "in-driver"]


def _queued(*ids: str) -> list[dict]:
    return [{"status": 202, "body": {"id": request_id}} for request_id in ids]


def _polled(snapshot: dict, step: int, flags: list[dict], results: list[dict]) -> dict:
    fresh = _with_flags(snapshot, flags)
    fresh["generated_at_epoch"] = snapshot["generated_at_epoch"] + 2 * step
    fresh["settings"] = dict(fresh.get("settings") or {}, results=results)
    return fresh


def _gate(ticket_id: str, owner: str) -> dict:
    return _flag(ticket_id, "critical-path-blocker", f"gate {ticket_id}", {"who": owner})


@needs_node
def test_each_group_action_still_sends_after_the_other_one_was_pressed(tmp_path: Path, empty: dict) -> None:
    snapshot = _gate_flags(empty)
    app = render_static_assets(snapshot)["app.js"]
    take_first = run_harness(
        tmp_path / "take", INBOX_HARNESS, app, snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None], YOURS_TAB, ["force", LET_DRIVER],
         ["settle", None]],
        evals=SESSION | {PASS_URL: _queued("take-1", "give-1")})
    assert {"force": LET_DRIVER, "disabled": False} in take_first["steps"]
    assert [post["body"]["op"] for post in take_first["posts"] if post["url"] == PASS_URL] == ["take", "pass"]
    assert take_first["posts"][-1]["body"] == _give_body("303", "")
    pass_first = run_harness(
        tmp_path / "pass", INBOX_HARNESS, app, snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["force", LET_DRIVER], ["settle", None], DRIVER_TAB, ["force", "Take it"],
         ["settle", None]],
        evals=SESSION | {PASS_URL: _queued("give-1", "take-1")})
    assert {"force": "Take it", "disabled": False} in pass_first["steps"]
    posts = [post["body"] for post in pass_first["posts"] if post["url"] == PASS_URL]
    assert posts == [_give_body("303", ""), {"target": "owner", "op": "take", "items": [
        _flag_item("301", "critical-path-blocker"), _flag_item("302", "critical-path-blocker")]}]


@needs_node
def test_a_take_shows_its_refusal_after_its_cause_is_gone(tmp_path: Path, empty: dict) -> None:
    snapshot = _with_flags(empty, [_gate("301", "driver"), _gate("302", "driver")])
    refused = [_owner_take("take-1", "refused", "not-waiting")]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None], ["poll", _polled(snapshot, 1, [], refused)],
         ["settle", None], ["snap", ["in-driver"]], ["poll", _polled(snapshot, 2, [], refused)], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued("take-1")})
    line = 'class="in-pass-out bad" role="status">refused: not-waiting</p>'
    first = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert line in first["in-driver"] and line in out["html"]["in-driver"]
    assert "Nothing is flagged for the driver." in out["text"]["in-driver"]


@needs_node
def test_take_it_posts_one_take_for_a_full_group(tmp_path: Path, empty: dict) -> None:
    repo = "a" * 39 + "/" + "b" * 100
    flags = [{**_gate(f"{n:064d}", "driver"), "repo": repo} for n in range(dashboard.DRIVER_INBOX_LIMIT)]
    snapshot = _with_flags(empty, flags)
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None]],
        evals=SESSION | {PASS_URL: _queued("take-1", "take-2")})
    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert bodies == [{"target": "owner", "op": "take", "items": [
        {"repo": repo, "ticket_id": flag["ticket_id"], "subject": "flag:critical-path-blocker", "expect": None}
        for flag in flags]}]


@needs_node
def test_a_pass_covers_its_group_inside_the_queue_cap_and_keeps_what_was_accepted(
    tmp_path: Path, empty: dict,
) -> None:
    from tests.test_dashboard_http import server_module

    window = 10
    assert window < server_module.MAX_PENDING
    ids = [str(400 + n) for n in range(window + 2)]
    snapshot = _with_flags(empty, [_gate(ticket_id, "approver") for ticket_id in ids])
    moved = [_gate(ticket_id, "driver" if n < window else "approver") for n, ticket_id in enumerate(ids)]
    first = [_owner_pass(f"give-{n}", "applied", None) for n in range(window)]
    every = first + [_owner_pass(f"give-{n}", "applied", None) for n in (window, window + 1)]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["force", LET_DRIVER], ["settle", None], ["posted", None],
         ["poll", _polled(snapshot, 1, moved, first)], ["settle", None], ["posted", None],
         ["snap", ["in-yours", "in-driver"]],
         ["poll", _polled(snapshot, 2, moved, first)], ["settle", None], ["posted", None],
         ["poll", _polled(snapshot, 3, [_gate(t, "driver") for t in ids], every)], ["settle", None]],
        evals=SESSION | {PASS_URL: [*_queued(*(f"give-{n}" for n in range(window))),
                                    {"status": 429, "body": {"error": "busy"}},
                                    *_queued(f"give-{window}", f"give-{window + 1}")]})
    assert [step["posted"] for step in out["steps"] if "posted" in step] == [window, window + 1, window + 3]
    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert bodies == [_give_body(t, "") for t in ids[:window + 1]] + [_give_body(t, "") for t in ids[window:]]
    busy = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert "error" not in busy["in-yours"] + busy["in-driver"]
    assert QUEUED_LINE in _section_of(busy["in-yours"], "gate")
    gate = _section_of(out["html"]["in-driver"], "gate")
    assert APPLIED_LINE in gate and QUEUED not in gate


@needs_node
def test_a_pass_finishes_when_its_results_left_the_audit_tail(tmp_path: Path, empty: dict) -> None:
    snapshot = _given_flags(empty)
    app = render_static_assets(snapshot)["app.js"]
    flags = snapshot["driver_inbox"]
    owned = lambda *owners: [{**flag, "owner": {"who": who}} for flag, who in zip(flags, owners)]
    other = _asked([{"id": f"other-{n}", "target": "intake", "field": "paused", "result": "applied", "error": None}
                    for n in range(dashboard.SETTINGS_RESULTS - 1)], LOGGED_AT)
    give0 = [_owner_pass("give-0", "applied", None)]
    tail = [_owner_pass("give-1", "applied", None), *other]
    out = run_harness(
        tmp_path, INBOX_HARNESS, app, snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["force", LET_DRIVER], ["settle", None],
         ["poll", _polled(snapshot, 1, owned("driver", "approver", "driver"), give0)], ["settle", None],
         ["poll", _polled(snapshot, 2, owned("driver", "driver", "driver"), tail)], ["settle", None],
         DRIVER_TAB, TAKE_GATE, ["settle", None],
         ["poll", _polled(snapshot, 3, owned("approver", "approver", "driver"),
                          [*tail[1:], _owner_take("take-1", "applied", None)])], ["settle", None],
         YOURS_TAB, ["force", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("give-0", "give-1", "take-1", "give-2", "give-3")})
    assert {"force": LET_DRIVER, "disabled": False} in out["steps"]
    assert len([post for post in out["posts"] if post["url"] == PASS_URL]) == 5
    unseen = run_harness(
        tmp_path / "unseen", INBOX_HARNESS, app, snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["force", LET_DRIVER], ["settle", None],
         ["poll", _polled(snapshot, 1, owned("driver", "driver", "driver"), other)], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("give-0", "give-1")})
    gate = _section_of(unseen["html"]["in-driver"], "gate")
    assert APPLIED_LINE in gate and QUEUED not in gate


def _panes(out: dict) -> str:
    return "".join(out["html"][key] for key in ("in-yours", "in-driver"))


@needs_node
def test_a_take_whose_refusal_left_the_audit_tail_unlocks_its_cause(tmp_path: Path, empty: dict) -> None:
    snapshot = _with_flags(empty, [_gate("301", "driver"), _gate("302", "driver")])
    other = _asked([_owner_take(f"other-{n}", "applied", None) for n in range(dashboard.SETTINGS_RESULTS)],
                   LOGGED_AT)
    later = [_gate("301", "driver")]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None],
         ["poll", _polled(snapshot, 1, later, other)], ["settle", None],
         ["poll", _polled(snapshot, 2, later, other)], ["settle", None], ["force", "Take it"], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("take-1", "take-2")})
    assert {"force": "Take it", "disabled": False} in out["steps"]
    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert bodies[1] == {"target": "owner", "op": "take", "items": [_flag_item("301", "critical-path-blocker")]}


@needs_node
def test_a_pass_whose_refusal_left_the_audit_tail_unlocks_its_cause(tmp_path: Path, empty: dict) -> None:
    snapshot = _given_flags(empty)
    other = _asked([_owner_take(f"other-{n}", "applied", None) for n in range(dashboard.SETTINGS_RESULTS - 1)],
                   LOGGED_AT)
    tail = [_owner_pass("give-1", "applied", None), *other]
    later = [_gate("306", "driver"), _gate("399", "approver"), _flag("304", "ci-silent", "no check run")]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["force", LET_DRIVER], ["settle", None],
         ["poll", _polled(snapshot, 1, later, tail)], ["settle", None],
         ["poll", _polled(snapshot, 2, later, tail)], ["settle", None],
         ["snap", ["in-yours", "in-driver"]], ["force", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("give-0", "give-1", "give-2")})
    shown = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert 'class="in-pass-out bad" role="status">refused: not-waiting</p>' in "".join(shown.values())
    assert {"force": LET_DRIVER, "disabled": False} in out["steps"]
    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert bodies == [_give_body("303", ""), _give_body("306", ""), _give_body("399", "")]


@needs_node
def test_a_take_shows_its_own_refusal_after_another_tab_moved_the_flags(tmp_path: Path, empty: dict) -> None:
    snapshot = _with_flags(empty, [_gate("301", "driver"), _gate("302", "driver")])
    moved = [_gate("301", "approver"), _gate("302", "approver")]
    theirs = [_owner_take("their-take", "applied", None)]
    mine = [*theirs, _owner_take("take-1", "refused", "already-taken")]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None],
         ["poll", _polled(snapshot, 1, moved, theirs)], ["settle", None],
         ["poll", _polled(snapshot, 2, moved, mine)], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued("take-1")})
    panes = _panes(out)
    assert 'class="in-pass-out bad" role="status">refused: already-taken</p>' in panes
    assert APPLIED_LINE not in panes


@needs_node
def test_a_pass_shows_its_own_refusal_after_another_tab_passed_the_flag(tmp_path: Path, empty: dict) -> None:
    snapshot = _with_flags(empty, [_gate("301", "approver")])
    moved = [_gate("301", "driver")]
    theirs = [_owner_pass("their-give", "applied", None)]
    mine = [*theirs, _owner_pass("give-1", "refused", "already-passed")]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["focus", ["data-give", "note"]], ["type", "go ahead"], ["force", LET_DRIVER],
         ["settle", None], ["poll", _polled(snapshot, 1, moved, theirs)], ["settle", None],
         ["poll", _polled(snapshot, 2, moved, mine)], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued("give-1")})
    assert [post["body"] for post in out["posts"] if post["url"] == PASS_URL] == [
        {"target": "owner", "op": "pass", **_flag_item("301", "critical-path-blocker"), "note": "go ahead"}]
    panes = _panes(out)
    assert 'class="in-pass-out bad" role="status">refused: already-passed</p>' in panes
    assert APPLIED_LINE not in panes


ASKED_AT = "2026-12-04T10:00:00Z"
LOGGED_AT = "2026-12-04T10:00:05Z"
UNLOGGED_LINE = 'class="in-pass-out muted" role="status">unknown: its result left the settings log</p>'


def _queued_at(*ids: str) -> list[dict]:
    return [{"status": 202, "body": {"id": request_id, "requested_at": ASKED_AT}} for request_id in ids]


def _asked(rows: list[dict], at: str) -> list[dict]:
    return [{**row, "requested_at": at} for row in rows]


@needs_node
def test_a_take_whose_flags_recurred_unlocks_once_a_later_request_is_logged(tmp_path: Path, empty: dict) -> None:
    snapshot = _with_flags(empty, [_gate("301", "driver"), _gate("302", "driver")])
    app = render_static_assets(snapshot)["app.js"]
    other = [_owner_take(f"other-{n}", "applied", None) for n in range(dashboard.SETTINGS_RESULTS)]
    recurred = [_gate("301", "driver"), _gate("302", "driver")]
    items = [_flag_item("301", "critical-path-blocker"), _flag_item("302", "critical-path-blocker")]

    def run(path: Path, at: str) -> dict:
        tail = _asked(other, at)
        return run_harness(
            path, INBOX_HARNESS, app, snapshot, "inbox", INBOX_IDS,
            [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None],
             ["poll", _polled(snapshot, 1, recurred, tail)], ["settle", None],
             ["poll", _polled(snapshot, 2, recurred, tail)], ["settle", None], ["force", "Take it"],
             ["settle", None]],
            evals=SESSION | {PASS_URL: _queued_at("take-1", "take-2")})

    later = run(tmp_path / "later", LOGGED_AT)
    assert {"force": "Take it", "disabled": False} in later["steps"]
    assert [post["body"] for post in later["posts"] if post["url"] == PASS_URL] == [
        {"target": "owner", "op": "take", "items": items}] * 2
    for name, at in (("earlier", "2026-12-04T09:59:59Z"), ("same second", ASKED_AT)):
        held = run(tmp_path / name, at)
        assert {"force": "Take it", "disabled": True} in held["steps"]
        assert len([post for post in held["posts"] if post["url"] == PASS_URL]) == 1
        assert QUEUED_LINE in _section_of(held["html"]["in-driver"], "gate")


@needs_node
def test_a_pass_whose_flag_recurred_unlocks_once_a_later_request_is_logged(tmp_path: Path, empty: dict) -> None:
    snapshot = _given_flags(empty)
    later = [_owner_take(f"other-{n}", "applied", None) for n in range(dashboard.SETTINGS_RESULTS - 2)]
    tail = [_owner_pass("give-1", "applied", None), *_asked(later, LOGGED_AT)]
    flags = [_gate("303", "approver"), _gate("306", "driver"), _gate("399", "approver"),
             _flag("304", "ci-silent", "no check run")]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["force", LET_DRIVER], ["settle", None],
         ["poll", _polled(snapshot, 1, flags, tail)], ["settle", None],
         ["poll", _polled(snapshot, 2, flags, tail)], ["settle", None],
         ["snap", ["in-yours", "in-driver"]], ["force", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("give-0", "give-1", "give-2", "give-3")})
    shown = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert UNLOGGED_LINE in shown["in-yours"]
    assert {"force": LET_DRIVER, "disabled": False} in out["steps"]
    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert bodies == [_give_body("303", ""), _give_body("306", ""), _give_body("303", ""), _give_body("399", "")]


@needs_node
def test_a_take_stays_queued_until_a_later_request_is_logged_even_when_its_flags_changed(
    tmp_path: Path, empty: dict,
) -> None:
    snapshot = _with_flags(empty, [_gate("301", "driver"), _gate("302", "driver")])
    cleared = [_gate("301", "driver")]
    unrelated = [_owner_take("other-1", "applied", None)]
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None],
         ["poll", _polled(snapshot, 1, cleared, _asked(unrelated, ASKED_AT))], ["settle", None],
         ["snap", ["in-driver"]], ["force", "Take it"], ["settle", None],
         ["poll", _polled(snapshot, 2, cleared, _asked(unrelated, LOGGED_AT))], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("take-1")})
    held = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert QUEUED_LINE in _section_of(held["in-driver"], "gate")
    assert {"force": "Take it", "disabled": True} in out["steps"]
    assert len([post for post in out["posts"] if post["url"] == PASS_URL]) == 1
    assert 'class="in-pass-out bad" role="status">refused: not-waiting</p>' in out["html"]["in-driver"]


def _broker_tail(path: Path, result: str, error: str) -> list[dict]:
    from types import SimpleNamespace

    from lib.account_settings import PairRequest
    from lib.settings_apply import append_audit
    from lib.signin_broker import Broker

    signin = PairRequest(id="signin-1", actor="maxharris1", requested_at=LOGGED_AT, op="signin",
                         account="test-account", device="box")
    path.mkdir(parents=True, exist_ok=True)
    audit = path / dashboard.SETTINGS_AUDIT
    append_audit(audit, Broker._entry(SimpleNamespace(clock=lambda: 0.0), signin, result, None, error))
    return dashboard._settings_results(audit, None)


@needs_node
def test_a_take_stays_queued_when_only_the_signin_broker_logged_a_later_request(
    tmp_path: Path, empty: dict,
) -> None:
    snapshot = _with_flags(empty, [_gate("301", "driver")])
    tail = _broker_tail(tmp_path / "audit", "failed", "cli-exit")
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], DRIVER_TAB, TAKE_GATE, ["settle", None],
         ["poll", _polled(snapshot, 1, [_gate("301", "driver")], tail)], ["settle", None],
         ["snap", ["in-driver"]], ["force", "Take it"], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("take-1", "take-2")})
    held = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert QUEUED_LINE in _section_of(held["in-driver"], "gate")
    assert {"force": "Take it", "disabled": True} in out["steps"]
    assert len([post for post in out["posts"] if post["url"] == PASS_URL]) == 1


@needs_node
def test_a_pass_stays_queued_when_only_the_signin_broker_logged_a_later_request(
    tmp_path: Path, empty: dict,
) -> None:
    snapshot = _with_flags(empty, [_gate("301", "approver")])
    tail = _broker_tail(tmp_path / "audit", "refused", "unreachable")
    out = run_harness(
        tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", INBOX_IDS,
        [["settle", None], ["focus", ["data-give", "note"]], ["type", "please check"], ["force", LET_DRIVER],
         ["settle", None], ["poll", _polled(snapshot, 1, [_gate("301", "approver")], tail)], ["settle", None],
         ["snap", ["in-yours"]], ["force", LET_DRIVER], ["settle", None]],
        evals=SESSION | {PASS_URL: _queued_at("give-1", "give-2")})
    held = [step["snap"] for step in out["steps"] if "snap" in step][0]
    assert QUEUED_LINE in held["in-yours"]
    assert {"force": LET_DRIVER, "disabled": True} in out["steps"]
    assert [post["body"] for post in out["posts"] if post["url"] == PASS_URL] == [_give_body("301", "please check")]


CARD_IDS = INBOX_IDS + ["in-card", "in-toast"]
PASSED_ROW = 'data-key="acme/app#W-1" tabindex="0" aria-current="true"'


def _passed(seeded: dict, owner: str = "driver", *, why: str = "stuck",
            actions: tuple[str, ...] = ("retry", "close")) -> dict:
    template = seeded["tickets"][0]
    row = dict(_waiting(template, why, comment_id=None, actions=actions),
               owner={"who": owner, "note": "hold the merge"})
    return _with_flags(_with_rows(seeded, [row, _waiting(template, "question", comment_id=None, ticket_id="W-2")]), [])


def _on_card(tmp_path: Path, snapshot: dict, api: dict, owner: str, actions: list) -> dict:
    tab = [DRIVER_TAB] if owner == "driver" else []
    return run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                       [["settle", None], *tab, PICK, ["settle", None], *actions], evals=api)


@needs_node
def test_a_passed_row_shows_its_options_on_the_driver_tab_across_a_poll(tmp_path: Path, seeded: dict) -> None:
    snapshot = _passed(seeded)
    out = _on_card(tmp_path, snapshot, SESSION, "driver", [["snap", CARD_IDS], ["poll", _bumped(snapshot)],
                                                           ["snap", CARD_IDS], YOURS_TAB, ["record", "yours"]])
    snaps = [step for step in out["steps"] if "snap" in step]
    assert len(snaps) == 2
    for step in snaps:
        card, panel = step["snap"]["in-card"], step["snap"]["in-driver"]
        assert _acts(card) == [("retry", "Requeue"), ("close", "Close")]
        assert 'id="in-card"' in panel and PASSED_ROW in panel
        assert step["hidden"]["in-driver"] is False
        assert LET_DRIVER not in card
    assert out["html"]["in-card"] == EMPTY_CARD
    assert 'id="in-card"' not in out["html"]["in-driver"]
    (record,) = [step for step in out["steps"] if "record" in step]
    assert record["kids"].index("in-card") == record["kids"].index("in-list") + 1


@needs_node
@pytest.mark.parametrize("owner", ["approver", "driver"])
def test_send_on_a_passed_row_posts_the_yours_act_body(tmp_path: Path, seeded: dict, owner: str) -> None:
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _on_card(tmp_path, _passed(seeded, owner), api, owner, [
        ["press", ["data-act", "close"]], ["settle", None], ["button", "Send now"], ["settle", None]])
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"] == {"repo": "acme/app", "ticket_id": "W-1", "action": "close", "expect_state": "waiting-max",
                            "expect_why": "stuck"}
    assert POSTED in out["text"]["in-toast"]
    assert f'href="{COMMENT_URL}"' in out["html"]["in-toast"]


def _passed_with_repeats(seeded: dict) -> dict:
    snapshot = _passed(seeded)
    snapshot["tickets"].extend(_repeats(seeded["tickets"][0], 2))
    return snapshot


def _card_snaps(out: dict) -> list[dict]:
    return [step["snap"] for step in out["steps"] if "snap" in step]


@needs_node
def test_a_running_yours_batch_does_not_block_picking_a_passed_row_on_the_driver_tab(tmp_path: Path,
                                                                                      seeded: dict) -> None:
    snapshot = _passed_with_repeats(seeded)
    answers = [{"status": 201, "body": {"url": COMMENT_URL}, "hold": True},
               {"status": 201, "body": {"url": COMMENT_URL}}]
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                      [["settle", None], OPEN_BULK, ["settle", None], ["button", "Send to all 2"], ["settle", None],
                       DRIVER_TAB, PICK, ["settle", None], ["posted", None], ["snap", CARD_IDS],
                       ["release", None], ["settle", None], YOURS_TAB, ["settle", None], ["snap", CARD_IDS]],
                      evals=SESSION | {ACT_URL: answers})
    driver, yours = _card_snaps(out)
    assert {"posted": 1} in out["steps"]
    assert _acts(driver["in-card"]) == [("retry", "Requeue"), ("close", "Close")]
    assert PASSED_ROW in driver["in-driver"]
    assert [post["body"]["ticket_id"] for post in out["posts"] if post["url"] == ACT_URL] == ["R-1", "R-2"]
    assert _results(yours["in-card"]) == ["posted the comment ↗", "posted the comment ↗"]


@needs_node
def test_picking_a_passed_row_keeps_the_unread_yours_batch_results(tmp_path: Path, seeded: dict) -> None:
    snapshot = _passed_with_repeats(seeded)
    answers = [{"status": 201, "body": {"url": COMMENT_URL}, "hold": True},
               {"status": 409, "body": {"error": "not-applicable"}}]
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                      [["settle", None], OPEN_BULK, ["settle", None], ["button", "Send to all 2"], ["settle", None],
                       DRIVER_TAB, ["release", None], ["settle", None], PICK, ["settle", None], ["snap", CARD_IDS],
                       YOURS_TAB, ["settle", None], ["snap", CARD_IDS]],
                      evals=SESSION | {ACT_URL: answers})
    driver, yours = _card_snaps(out)
    assert _acts(driver["in-card"]) == [("retry", "Requeue"), ("close", "Close")]
    assert _results(yours["in-card"]) == ["posted the comment ↗", "not applicable"]


@needs_node
def test_opening_the_yours_batch_keeps_the_driver_tab_pick(tmp_path: Path, seeded: dict) -> None:
    snapshot = _passed_with_repeats(seeded)
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                      [["settle", None], DRIVER_TAB, PICK, ["settle", None], YOURS_TAB, OPEN_BULK, ["settle", None],
                       ["snap", CARD_IDS], DRIVER_TAB, ["settle", None], ["snap", CARD_IDS]],
                      evals=SESSION)
    yours, driver = _card_snaps(out)
    assert "Send to all 2" in yours["in-card"]
    assert _acts(driver["in-card"]) == [("retry", "Requeue"), ("close", "Close")]
    assert PASSED_ROW in driver["in-driver"]


PICK_W2 = ["click", {"attr": {"data-key": "acme/app#W-2"}}]
NOTE = "Not needed."


def _all_driver(snapshot: dict) -> dict:
    fresh = _bumped(snapshot)
    for row in fresh["tickets"]:
        row["owner"] = {"who": "driver", "note": "hold the merge"}
    return fresh


def _two_picks(tmp_path: Path, snapshot: dict, first: list, second: list, poll: dict) -> dict:
    return run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                       [["settle", None], *first, ["settle", None], *second, ["settle", None],
                        ["press", ["data-act", "answer"]], ["settle", None], ["type", NOTE], ["poll", poll],
                        ["settle", None], ["value", None], ["focused", "data-note"]], evals=SESSION)


@needs_node
def test_a_poll_keeps_the_driver_pick_and_its_draft_when_a_yours_pick_joins_the_driver_tab(tmp_path: Path,
                                                                                           seeded: dict) -> None:
    snapshot = _passed(seeded, why="question", actions=("answer", "close"))
    out = _two_picks(tmp_path, snapshot, [PICK_W2], [DRIVER_TAB, PICK], _all_driver(snapshot))
    card = out["html"]["in-card"]
    assert "W-1" in card and "W-2" not in card
    assert {"value": NOTE} in out["steps"] and {"focused": ["input", "bar"]} in out["steps"]
    assert PASSED_ROW in out["html"]["in-driver"]


@needs_node
def test_a_poll_keeps_the_driver_pick_while_its_send_is_in_flight(tmp_path: Path, seeded: dict) -> None:
    snapshot = _passed(seeded)
    api = SESSION | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}, "hold": True}}
    out = run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                      [["settle", None], PICK_W2, ["settle", None], DRIVER_TAB, PICK, ["settle", None],
                       ["press", ["data-act", "close"]], ["settle", None], ["button", "Send now"],
                       ["settle", None], ["poll", _all_driver(snapshot)], ["settle", None], ["snap", ["in-toast"]],
                       ["release", None], ["settle", None]], evals=api)
    assert [post["body"]["ticket_id"] for post in out["posts"] if post["url"] == ACT_URL] == ["W-1"]
    (sending,) = [step for step in out["steps"] if "snap" in step]
    assert sending["hidden"]["in-toast"] is False and "Close" in sending["snap"]["in-toast"]
    assert "title stuck" in out["html"]["in-card"]
    assert POSTED in out["text"]["in-toast"] and POSTED not in out["text"]["in-card"]
    assert PASSED_ROW in out["html"]["in-driver"]


@needs_node
def test_a_poll_keeps_the_yours_pick_when_a_driver_pick_comes_back_to_yours(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    picked = _waiting(template, "question", comment_id=None, actions=("answer", "close"))
    passed = dict(_waiting(template, "stuck", comment_id=None, ticket_id="W-2"),
                  owner={"who": "driver", "note": "hold the merge"})
    snapshot = _with_flags(_with_rows(seeded, [picked, passed]), [])
    back = _bumped(snapshot)
    back["tickets"][1]["owner"] = {"who": "approver", "note": None}
    out = _two_picks(tmp_path, snapshot, [DRIVER_TAB, PICK_W2], [YOURS_TAB, PICK], back)
    card = out["html"]["in-card"]
    assert "title question" in card and "title stuck" not in card
    assert 'data-key="acme/app#W-1" tabindex="0" aria-current="true"' in out["html"]["in-list"]


def _rows(seeded: dict, *ids: str, why: str = "stuck", actions: tuple[str, ...] = ("retry", "close"),
          passed: tuple[str, ...] = ()) -> dict:
    template = seeded["tickets"][0]
    rows = []
    for n, ticket_id in enumerate(ids):
        row = dict(_waiting(template, why, comment_id=None, actions=actions, ticket_id=ticket_id),
                   state_age_seconds=4000 - 100 * n)
        if ticket_id in passed:
            row["owner"] = {"who": "driver", "note": "hold the merge"}
        rows.append(row)
    return _with_flags(_with_rows(seeded, rows), [])


def _flow(tmp_path: Path, snapshot: dict, api: dict, actions: list) -> dict:
    return run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox", CARD_IDS,
                       [["settle", None], *actions], evals=api)


def _dim(html: str) -> list[str]:
    return re.findall(r'class="in-row in-dim" data-key="acme/app#([^"]*)"', html)


def _current(html: str) -> list[str]:
    return re.findall(r'data-key="acme/app#([^"]*)" tabindex="0" aria-current="true"', html)


def _card_id(html: str) -> str:
    return htmllib.unescape(re.search(r'<span class="in-card-id">([^<]*)</span>', html).group(1))


def _pick(ticket_id: str) -> list:
    return ["click", {"attr": {"data-key": f"acme/app#{ticket_id}"}}]


POSTS = {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
SNAP = ["snap", CARD_IDS]


@needs_node
def test_a_queued_act_dims_its_row_and_picks_the_next_undimmed_row(tmp_path: Path, seeded: dict) -> None:
    out = _flow(tmp_path, _rows(seeded, "W-1", "W-2", "W-3"), SESSION | POSTS, [
        _pick("W-2"), ["settle", None], ["focus", ["data-act", "close"]], *CLOSE_HELD, ["focused", "data-key"], SNAP,
        *RETRY_HELD, SNAP, *CLOSE_HELD, SNAP])
    first, second, third = _card_snaps(out)
    assert (_dim(first["in-list"]), _current(first["in-list"])) == (["W-2"], ["W-3"])
    assert _card_id(first["in-card"]).startswith("app#W-3")
    assert {"focused": ["li", "acme/app#W-3"]} in out["steps"]
    assert (_dim(second["in-list"]), _current(second["in-list"])) == (["W-2", "W-3"], ["W-1"])
    assert _card_id(second["in-card"]).startswith("app#W-1")
    assert (_dim(third["in-list"]), _current(third["in-list"])) == (["W-1", "W-2", "W-3"], ["W-1"])
    assert _card_id(third["in-card"]).startswith("app#W-1")


@needs_node
def test_undo_undims_the_row_and_restores_the_pick(tmp_path: Path, seeded: dict) -> None:
    out = _flow(tmp_path, _rows(seeded, "W-1", "W-2"), SESSION | POSTS, [
        PICK, ["settle", None], *CLOSE_HELD, SNAP, ["button", "Undo"], ["timers", None]])
    (held,) = _card_snaps(out)
    assert (_dim(held["in-list"]), _current(held["in-list"])) == (["W-1"], ["W-2"])
    assert (_dim(out["html"]["in-list"]), _current(out["html"]["in-list"])) == ([], ["W-1"])
    assert _card_id(out["html"]["in-card"]).startswith("app#W-1")
    assert out["posts"] == []


@needs_node
def test_a_posted_row_stays_dim_until_the_next_poll(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    out = _flow(tmp_path, snapshot, SESSION | POSTS, [
        PICK, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None], SNAP,
        ["button", "Dismiss"], SNAP, ["poll", _bumped(snapshot)], ["settle", None]])
    posted, dismissed = _card_snaps(out)
    assert _dim(posted["in-list"]) == ["W-1"] and POSTED in posted["in-toast"]
    assert _dim(dismissed["in-list"]) == ["W-1"] and dismissed["in-toast"] == ""
    assert _dim(out["html"]["in-list"]) == []
    assert _current(out["html"]["in-list"]) == ["W-2"]


@needs_node
def test_a_dropped_held_act_undims_its_row(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    moved = _bumped(snapshot)
    moved["tickets"][0]["wait"]["detail"] = "a new stop"
    out = _flow(tmp_path, snapshot, SESSION | POSTS, [
        PICK, ["settle", None], *CLOSE_HELD, SNAP, ["poll", moved], ["settle", None], ["timers", None]])
    (held,) = _card_snaps(out)
    assert _dim(held["in-list"]) == ["W-1"]
    assert _dim(out["html"]["in-list"]) == []
    assert out["hidden"]["in-toast"] is True
    assert out["posts"] == []


@needs_node
def test_the_repeat_stop_batch_skips_a_dimmed_row(tmp_path: Path, seeded: dict, repeats: dict) -> None:
    out = _flow(tmp_path, _with_flags(repeats, []), SESSION | POSTS, [
        PICK_REPEAT, ["settle", None], *CLOSE_HELD, OPEN_BULK, ["settle", None], SNAP,
        ["button", "Send to all 2"], ["settle", None], ["button", "Undo"], ["timers", None]])
    (opened,) = _card_snaps(out)
    assert "Send to all 2" in opened["in-card"]
    assert _ids(opened["in-card"]) == ["app#R-2 (PR #7)", "app#R-3 (PR #7)"]
    assert [(post["body"]["ticket_id"], post["body"]["action"]) for post in out["posts"] if post["url"] == ACT_URL] == [
        ("R-2", "another-round"), ("R-3", "another-round")]


MOVED_HEAD = "b" * 40
OPEN_CASES = {
    "refused": ("stuck", ("retry", "close"), "close", {"status": 409, "body": {"error": "not-applicable"}},
                "This action no longer applies to the ticket. Nothing was posted."),
    "moved": ("awaiting-ok", ("ok", "close"), "ok", {"status": 409, "body": {"error": "head-changed", "head": MOVED_HEAD}},
              "The PR head moved to bbbbbbb."),
}


@needs_node
@pytest.mark.parametrize("case", OPEN_CASES)
def test_a_refused_act_undims_its_row_and_open_picks_it(tmp_path: Path, seeded: dict, case: str) -> None:
    why, actions, action, reply, sentence = OPEN_CASES[case]
    out = _flow(tmp_path, _rows(seeded, "W-1", "W-2", why=why, actions=actions), SESSION | HEAD_OK | {ACT_URL: reply}, [
        PICK, ["settle", None], ["press", ["data-act", action]], ["settle", None], ["button", "Send now"],
        ["settle", None], SNAP, ["button", "Open"], ["focused", "data-key"]])
    (refused,) = _card_snaps(out)
    assert (_dim(refused["in-list"]), _current(refused["in-list"])) == ([], ["W-2"])
    assert sentence in htmllib.unescape(refused["in-toast"]) and ">Open</button>" in refused["in-toast"]
    assert _current(out["html"]["in-list"]) == ["W-1"]
    assert _card_id(out["html"]["in-card"]).startswith("app#W-1")
    assert {"focused": ["li", "acme/app#W-1"]} in out["steps"]
    assert sentence in htmllib.unescape(out["html"]["in-toast"])


@needs_node
def test_open_picks_the_row_on_its_own_tab(tmp_path: Path, seeded: dict) -> None:
    api = SESSION | {ACT_URL: {"status": 409, "body": {"error": "not-applicable"}, "hold": True}}
    out = _flow(tmp_path, _rows(seeded, "W-1", "W-2", passed=("W-1",)), api, [
        DRIVER_TAB, PICK, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None], YOURS_TAB,
        ["release", None], ["settle", None], ["button", "Open"]])
    assert out["hidden"]["in-driver"] is False and out["hidden"]["in-yours"] is True
    assert _current(out["html"]["in-driver"]) == ["W-1"]
    assert _card_id(out["html"]["in-card"]).startswith("app#W-1")


@needs_node
def test_a_passed_row_act_dims_and_advances_among_the_passed_rows(tmp_path: Path, seeded: dict) -> None:
    out = _flow(tmp_path, _rows(seeded, "W-1", "W-2", "W-3", passed=("W-1", "W-3")), SESSION | POSTS, [
        PICK_W2, ["settle", None], DRIVER_TAB, PICK, ["settle", None], *CLOSE_HELD, SNAP, YOURS_TAB, SNAP,
        DRIVER_TAB, ["button", "Undo"], SNAP])
    driver, yours, undone = _card_snaps(out)
    assert (_dim(driver["in-driver"]), _current(driver["in-driver"])) == (["W-1"], ["W-3"])
    assert _card_id(driver["in-card"]).startswith("app#W-3")
    assert (_dim(yours["in-list"]), _current(yours["in-list"])) == ([], ["W-2"])
    assert _card_id(yours["in-card"]).startswith("app#W-2")
    assert (_dim(undone["in-driver"]), _current(undone["in-driver"])) == ([], ["W-1"])
    assert _card_id(undone["in-card"]).startswith("app#W-1")
    assert out["posts"] == []


@needs_node
def test_a_posted_dim_outlasts_a_redraw_of_the_same_snapshot(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    api = SESSION | {ACT_URL: [{"status": 201, "body": {"url": COMMENT_URL}}, {"status": 401, "body": {"error": "no-session"}}]}
    out = _flow(tmp_path, snapshot, api, [
        PICK, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None], *CLOSE_HELD,
        ["button", "Send now"], ["settle", None], SNAP, ["poll", _bumped(snapshot)], ["settle", None]])
    (redrawn,) = _card_snaps(out)
    assert _dim(redrawn["in-list"]) == ["W-1"] and POSTED in redrawn["in-toast"]
    assert _dim(out["html"]["in-list"]) == []


@needs_node
def test_undo_of_a_second_act_keeps_the_posted_dim_on_its_row(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    out = _flow(tmp_path, snapshot, SESSION | POSTS, [
        PICK, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None], PICK, ["settle", None],
        *RETRY_HELD, ["button", "Undo"], SNAP, ["poll", _bumped(snapshot)], ["settle", None]])
    (undone,) = _card_snaps(out)
    assert (_dim(undone["in-list"]), _current(undone["in-list"])) == (["W-1"], ["W-1"])
    assert _dim(out["html"]["in-list"]) == []
    assert [post["body"]["action"] for post in out["posts"] if post["url"] == ACT_URL] == ["close"]


@needs_node
def test_the_repeat_stop_button_follows_the_dims(tmp_path: Path, seeded: dict) -> None:
    out = _flow(tmp_path, _with_flags(_with_rows(seeded, _repeats(seeded["tickets"][0], 2)), []), SESSION | POSTS, [
        PICK_REPEAT, ["settle", None], *CLOSE_HELD, SNAP, ["button", "Undo"], SNAP])
    held, undone = _card_snaps(out)
    assert _dim(held["in-list"]) == ["R-1"]
    assert ROUND not in _head_acts(held["in-list"])[REPEAT_HEAD]
    assert (_dim(undone["in-list"]), _current(undone["in-list"])) == ([], ["R-1"])
    assert ROUND in _head_acts(undone["in-list"])[REPEAT_HEAD]


REFUSED = {ACT_URL: {"status": 409, "body": {"error": "not-applicable"}}}


@needs_node
def test_open_clears_a_filter_that_hides_the_refused_row(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    snapshot["tickets"][1]["repo"] = "acme/other"
    out = _flow(tmp_path, snapshot, SESSION | REFUSED, [
        PICK, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None],
        ["click", {"attr": {"data-repo": "acme/other"}}], ["settle", None], SNAP, ["button", "Open"]])
    (filtered,) = _card_snaps(out)
    assert "acme/app#W-1" not in filtered["in-list"]
    assert _current(out["html"]["in-list"]) == ["W-1"]
    assert _card_id(out["html"]["in-card"]).startswith("app#W-1")
    assert 'aria-pressed="true"' not in out["html"]["in-list"]


@needs_node
def test_open_follows_a_row_that_moved_to_the_driver_tab(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    passed = _bumped(snapshot)
    passed["tickets"][0]["owner"] = {"who": "driver", "note": "hold the merge"}
    out = _flow(tmp_path, snapshot, SESSION | REFUSED, [
        PICK, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None], ["poll", passed],
        ["settle", None], ["button", "Open"]])
    assert out["hidden"]["in-driver"] is False and out["hidden"]["in-yours"] is True
    assert _current(out["html"]["in-driver"]) == ["W-1"]
    assert _card_id(out["html"]["in-card"]).startswith("app#W-1")


@needs_node
def test_open_waits_for_a_running_batch_on_the_yours_tab(tmp_path: Path, seeded: dict, repeats: dict) -> None:
    api = SESSION | {ACT_URL: [{"status": 409, "body": {"error": "not-applicable"}},
                               {"status": 201, "body": {"url": COMMENT_URL}, "hold": True},
                               {"status": 201, "body": {"url": COMMENT_URL}},
                               {"status": 201, "body": {"url": COMMENT_URL}}]}
    out = _flow(tmp_path, _with_flags(repeats, []), api, [
        PICK_REPEAT, ["settle", None], *CLOSE_HELD, ["button", "Send now"], ["settle", None], OPEN_BULK,
        ["settle", None], ["type", "go"], ["button", "Send to all 3"], ["settle", None], ["force", "Open"], SNAP,
        ["release", None], ["settle", None], ["button", "Open"]])
    (running,) = _card_snaps(out)
    assert {"force": "Open", "disabled": True} in out["steps"]
    assert _current(running["in-list"]) == [] and "in-bulk-card" in running["in-card"]
    assert _current(out["html"]["in-list"]) == ["R-1"]
    assert _card_id(out["html"]["in-card"]).startswith("app#R-1")


def test_repo_chips_name_the_repos_on_the_list(repos: dict) -> None:
    listed = _list(render_pages(repos)["inbox.html"])
    assert '<div class="in-filters" role="group" aria-label="Filter the list">' in listed
    assert listed.count('<button class="in-filter" type="button" data-filter="unblocks" aria-pressed="false">'
                        'Unblocks others</button></div>') == 1
    assert _chips(listed) == [
        ("acme/app", "acme/app", "false"),
        ("Other/APP", "Other/APP", "false"),
        ("maxharris1/coo", "coo", "false"),
    ]
    assert "driver-only" not in listed


@needs_node
def test_a_repo_chip_keeps_that_repo(tmp_path: Path, repos: dict) -> None:
    assert [(kind.heading, [inbox.row_key(row) for row in rows]) for kind, rows in inbox.groups(repos, "OTHER/app")] == [
        ("A question for you", ["other/app#3"]),
    ]
    filtered = inbox.inbox_main(repos, repo="Other/APP")
    assert _groups(filtered) == [("A question for you", "1", ["other/app#3"])]
    assert "Stopped, needs a call" not in filtered and "A plan to approve" not in filtered
    assert _chips(_list(filtered)) == [
        ("acme/app", "acme/app", "false"),
        ("Other/APP", "Other/APP", "true"),
        ("maxharris1/coo", "coo", "false"),
    ]

    out = _script(tmp_path, repos, ["in-owners", "in-list"], [
        ["snap", ["in-owners", "in-list"]],
        ["press", ["data-repo", "Other/APP"]],
        ["focused", "data-repo"],
    ])
    (before,) = _card_snaps(out)
    yours = str(inbox.yours_waiting(repos))
    assert {key: count for key, count, _, _ in _cells(before["in-owners"])}["yours"] == yours
    assert {key: count for key, count, _, _ in _cells(out["html"]["in-owners"])}["yours"] == yours
    assert out["html"]["in-list"] == _list(filtered)
    assert {"focused": ["button", "Other/APP"]} in out["steps"]


@needs_node
def test_a_poll_that_empties_the_pressed_repo_says_nothing_matches(tmp_path: Path, repos: dict) -> None:
    polled = _bumped(repos)
    for row in polled["tickets"]:
        if row["repo"] == "acme/app":
            row["wait"] = None
    out = _script(tmp_path, repos, ["in-list"], [
        ["press", ["data-repo", "acme/app"]],
        ["poll", polled],
        ["snap", ["in-list"]],
        ["press", ["data-repo", "acme/app"]],
    ])
    (emptied,) = _card_snaps(out)
    assert emptied["in-list"] == _list(inbox.inbox_main(polled, repo="acme/app"))
    assert '<p class="empty">Nothing matches these chips.</p>' in emptied["in-list"]
    assert _chips(emptied["in-list"]) == [
        ("Other/APP", "Other/APP", "false"),
        ("maxharris1/coo", "coo", "false"),
        ("acme/app", "acme/app", "true"),
    ]
    assert out["html"]["in-list"] == _list(inbox.inbox_main(polled))
    assert _chips(out["html"]["in-list"]) == [
        ("Other/APP", "APP", "false"),
        ("maxharris1/coo", "coo", "false"),
    ]
    assert "Nothing matches these chips." not in out["html"]["in-list"]


UNBLOCKS = '<button class="in-filter" type="button" data-filter="unblocks" aria-pressed="{}">Unblocks others</button>'


def _held(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    snapshot = _with_flags(_with_rows(seeded, [
        _row(template, "1", "question", age=30, title="held by a ticket"),
        _row(template, "2", "stuck", age=20, title="held by a file"),
        _row(template, "78", "question", age=10, pr="78", source="#77", title="held by its source"),
        _row(template, "3", "plan-size", age=40, title="critical only"),
        _row(template, "4", "question", age=50, title="plain"),
    ]), [_flag("3", "critical-path-blocker", "gates others")])
    snapshot["feeder"] = _feeder([_hold("50", "acme/app#1"), _hold("51", "acme/app#2", "file"),
                                  _hold("52", "acme/app#77")])
    return snapshot


@needs_node
def test_unblocks_others_keeps_rows_holding_up_a_feeder_item(tmp_path: Path, seeded: dict) -> None:
    snapshot = _held(seeded)
    assert [(kind.heading, [inbox.row_key(row) for row in rows]) for kind, rows in
            inbox.groups(snapshot, unblocks=True)] == [
        ("A question for you", ["acme/app#1", "acme/app#78"]),
        ("Stopped, needs a call", ["acme/app#2"]),
    ]
    filtered = inbox.inbox_main(snapshot, unblocks=True)
    assert "A plan to approve" not in filtered and "critical only" not in filtered and "plain" not in filtered
    assert UNBLOCKS.format("true") in _list(filtered)

    polled = _bumped(snapshot)
    polled["feeder"] = _feeder([])
    out = _script(tmp_path, snapshot, ["in-owners", "in-list"], [
        ["press", ["data-filter", "unblocks"]],
        ["focused", "data-filter"],
        ["snap", ["in-owners", "in-list"]],
        ["poll", polled],
        ["snap", ["in-list"]],
        ["press", ["data-filter", "unblocks"]],
    ])
    pressed, emptied = _card_snaps(out)
    assert pressed["in-list"] == _list(filtered)
    assert {"focused": ["button", "unblocks"]} in out["steps"]
    yours = str(inbox.yours_waiting(snapshot))
    assert {key: count for key, count, _, _ in _cells(pressed["in-owners"])}["yours"] == yours == "5"

    assert emptied["in-list"] == _list(inbox.inbox_main(polled, unblocks=True))
    assert '<p class="empty">Nothing matches these chips.</p>' in emptied["in-list"]
    assert UNBLOCKS.format("true") in emptied["in-list"]
    assert out["html"]["in-list"] == _list(inbox.inbox_main(polled))
    assert UNBLOCKS.format("false") in out["html"]["in-list"]


@needs_node
def test_unblocks_others_with_a_repo_chip(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    snapshot = _with_rows(seeded, [
        _row(template, "1", "question", repo="acme/app", age=30, title="acme held"),
        _row(template, "2", "stuck", repo="acme/app", age=20, title="acme plain"),
        _row(template, "3", "question", repo="Other/APP", age=15, title="other held"),
        _row(template, "5", "question", repo="Other/APP", age=12, title="other plain"),
        _row(template, "4", "plan-size", repo="maxharris1/coo", age=10, title="coo plain"),
    ])
    snapshot["feeder"] = _feeder([_hold("50", "acme/app#1"), _hold("51", "Other/APP#3", "file")])

    def keyed(repo: str = "", unblocks: bool = False) -> list:
        return [(kind.heading, [inbox.row_key(row) for row in rows])
                for kind, rows in inbox.groups(snapshot, repo, unblocks=unblocks)]

    assert keyed("other/app", unblocks=True) == [("A question for you", ["other/app#3"])]
    assert keyed(unblocks=True) == [("A question for you", ["acme/app#1", "other/app#3"])]
    assert keyed("maxharris1/coo", unblocks=True) == []
    both = inbox.inbox_main(snapshot, repo="Other/APP", unblocks=True)
    assert _chips(_list(both)) == [
        ("acme/app", "acme/app", "false"),
        ("Other/APP", "Other/APP", "true"),
        ("maxharris1/coo", "coo", "false"),
    ]
    assert UNBLOCKS.format("true") in _list(both)
    nothing = inbox.inbox_main(snapshot, repo="maxharris1/coo", unblocks=True)
    assert '<p class="empty">Nothing matches these chips.</p>' in _list(nothing)

    out = run_harness(
        tmp_path,
        INBOX_HARNESS,
        render_static_assets(snapshot)["app.js"],
        snapshot,
        "inbox",
        ["in-list", "in-card", "in-owners"],
        [
            ["settle", None],
            ["click", {"attr": {"data-key": "other/app#5"}}],
            ["settle", None],
            ["press", ["data-repo", "Other/APP"]],
            ["press", ["data-filter", "unblocks"]],
            ["settle", None],
            ["snap", ["in-list", "in-card", "in-owners"]],
            ["press", ["data-repo", "Other/APP"]],
            ["settle", None],
            ["snap", ["in-list", "in-card"]],
            ["press", ["data-filter", "unblocks"]],
            ["settle", None],
            ["snap", ["in-list", "in-card"]],
            ["press", ["data-repo", "maxharris1/coo"]],
            ["press", ["data-filter", "unblocks"]],
            ["settle", None],
        ],
        evals=SESSION,
    )
    paired, alone, none = _card_snaps(out)
    assert _unacted(paired["in-list"]) == _list(both)
    assert paired["in-card"] == EMPTY_CARD
    yours = str(inbox.yours_waiting(snapshot))
    assert {key: count for key, count, _, _ in _cells(paired["in-owners"])}["yours"] == yours == "5"
    assert _unacted(alone["in-list"]) == _list(inbox.inbox_main(snapshot, unblocks=True))
    assert _unacted(none["in-list"]) == _list(inbox.inbox_main(snapshot))
    assert none["in-card"] == EMPTY_CARD
    assert out["html"]["in-list"] == _list(nothing)
    assert {key: count for key, count, _, _ in _cells(out["html"]["in-owners"])}["yours"] == yours


@needs_node
def test_a_repo_chip_clears_and_keeps_the_pick(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    a1 = _waiting(template, "question", comment_id=None, detail="detail A1", ticket_id="A1")
    a1.update(repo="acme/app", title="title A1", state_age_seconds=300)
    a2 = _waiting(template, "stuck", comment_id=None, detail="detail A2", ticket_id="A2")
    a2.update(repo="acme/app", title="title A2", state_age_seconds=200)
    b1 = _waiting(template, "question", comment_id=None, detail="detail B1", ticket_id="B1")
    b1.update(repo="Other/APP", title="title B1", state_age_seconds=100)
    snapshot = _with_rows(seeded, [a1, a2, b1])

    out = run_harness(
        tmp_path,
        INBOX_HARNESS,
        render_static_assets(snapshot)["app.js"],
        snapshot,
        "inbox",
        ["in-list", "in-card"],
        [
            ["settle", None],
            ["click", {"attr": {"data-key": "other/app#B1"}}],
            ["settle", None],
            ["press", ["data-repo", "acme/app"]],
            ["settle", None],
            ["snap", ["in-list", "in-card"]],
            ["click", {"attr": {"data-key": "acme/app#A1"}}],
            ["click", {"attr": {"data-key": "acme/app#A2"}}],
            ["settle", None],
            ["snap", ["in-list", "in-card"]],
            ["click", {"attr": {"data-key": "acme/app#A2"}}],
            ["click", {"attr": {"data-key": "acme/app#A1"}}],
            ["settle", None],
            ["snap", ["in-list", "in-card"]],
            ["press", ["data-repo", "acme/app"]],
            ["settle", None],
        ],
        evals=SESSION,
    )
    cleared, on_a2, on_a1 = _card_snaps(out)
    assert cleared["in-card"] == EMPTY_CARD
    assert "aria-current" not in cleared["in-list"]

    assert "title A2" in on_a2["in-card"] and "detail A2" in on_a2["in-card"] and "title A1" not in on_a2["in-card"]
    assert re.findall(r'data-key="([^"]*)" tabindex="0" aria-current="true"', on_a2["in-list"]) == ["acme/app#A2"]

    assert "title A1" in on_a1["in-card"] and "detail A1" in on_a1["in-card"] and "title A2" not in on_a1["in-card"]
    assert re.findall(r'data-key="([^"]*)" tabindex="0" aria-current="true"', on_a1["in-list"]) == ["acme/app#A1"]

    expected = _list(inbox.inbox_main(snapshot)).replace(
        'data-key="acme/app#A1" tabindex="0"',
        'data-key="acme/app#A1" tabindex="0" aria-current="true"',
    )
    assert _unacted(out["html"]["in-list"]) == expected
    assert 'data-key="other/app#B1"' in out["html"]["in-list"]
    assert "title A1" in out["html"]["in-card"]


@needs_node
def test_signed_out_card_omits_the_note_bar_and_signed_in_draws_it_under_tiles(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2", passed=("W-2",))
    signed_out = _flow(tmp_path / "out", snapshot, SIGNED_OUT, [_pick("W-1"), ["settle", None]])
    assert 'data-note="bar"' not in signed_out["html"]["in-card"]

    signed_in = _flow(tmp_path / "in", snapshot, SESSION, [
        _pick("W-1"), ["settle", None], SNAP,
        DRIVER_TAB, _pick("W-2"), ["settle", None], SNAP,
    ])
    yours_card, driver_card = (snap["in-card"] for snap in _card_snaps(signed_in))
    for card in (yours_card, driver_card):
        bars = re.findall(r'<input\b[^>]*data-note="bar"[^>]*>', card)
        assert len(bars) == 1, card
        assert 'type="text"' in bars[0]
        assert "<textarea" not in card
        opts_end = card.index("</div>", card.index('<div class="in-opts">'))
        assert card.index(bars[0]) > opts_end
    assert yours_card.index('data-note="bar"') < yours_card.index('<div class="in-pass">')


@needs_node
@pytest.mark.parametrize("draft", ["", "   \t "])
def test_a_blank_note_bar_sends_no_words(tmp_path: Path, seeded: dict, draft: str) -> None:
    out = _flow(tmp_path, _rows(seeded, "W-1"), SESSION | POSTS, [
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", draft],
        *CLOSE_HELD, ["timers", None],
    ])
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["action"] == "close"
    assert "words" not in post["body"]


@needs_node
def test_a_typed_note_rides_on_the_next_option_and_the_bar_clears_once_queued(tmp_path: Path, seeded: dict) -> None:
    out = _flow(tmp_path, _rows(seeded, "W-1"), SESSION | POSTS, [
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Keep the branch open."],
        *CLOSE_HELD, ["acted", None], ["focus", NOTE_BAR], ["value", None],
        ["timers", None], ["acted", None],
    ])
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 1]
    assert [step["value"] for step in out["steps"] if "value" in step] == [""]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["action"] == "close"
    assert post["body"]["words"] == "Keep the branch open."


@needs_node
def test_undo_puts_the_note_back_in_the_bar_only_when_blank(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    restored = _flow(tmp_path / "blank", snapshot, SESSION | POSTS, [
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Hold until Monday."],
        *CLOSE_HELD,
        ["button", "Undo"], ["settle", None],
        ["focus", NOTE_BAR], ["value", None],
        ["timers", None],
    ])
    assert [step["value"] for step in restored["steps"] if "value" in step] == ["Hold until Monday."]
    assert [post for post in restored["posts"] if post["url"] == ACT_URL] == []

    kept = _flow(tmp_path / "typed", snapshot, SESSION | POSTS, [
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Hold until Monday."],
        *CLOSE_HELD,
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["value", None], ["type", "Fresh note."],
        ["button", "Undo"], ["settle", None],
        ["focus", NOTE_BAR], ["value", None],
        ["timers", None],
    ])
    assert [step["value"] for step in kept["steps"] if "value" in step] == ["", "Fresh note."]
    assert [post for post in kept["posts"] if post["url"] == ACT_URL] == []


@needs_node
def test_the_note_bar_draft_survives_a_poll_with_text_and_focus_and_stays_per_wait(tmp_path: Path, seeded: dict) -> None:
    snapshot = _rows(seeded, "W-1", "W-2")
    out = _flow(tmp_path, snapshot, SESSION, [
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Draft one."],
        _pick("W-2"), ["settle", None],
        ["focus", NOTE_BAR], ["value", None], ["type", "Draft two."],
        ["poll", _bumped(snapshot)], ["settle", None],
        ["focused", "data-note"], ["value", None],
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["value", None],
    ])
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [["input", "bar"]]
    assert [step["value"] for step in out["steps"] if "value" in step] == ["", "Draft two.", "Draft one."]


@needs_node
@pytest.mark.parametrize("next_wait", [
    {"why": "question", "comment_id": "C2", "detail": None},
    {"why": "stuck", "comment_id": None, "detail": None},
])
def test_a_new_wait_on_the_same_ticket_starts_with_a_blank_bar(tmp_path: Path, seeded: dict, next_wait: dict) -> None:
    row = _waiting(seeded["tickets"][0], "question", comment_id="C1", actions=("answer", "close"))
    snapshot = _with_flags(_with_rows(seeded, [row]), [])
    moved = _bumped(snapshot)
    moved["tickets"][0]["wait"] = next_wait
    moved["tickets"][0]["actions"] = ["retry", "close"] if next_wait["why"] == "stuck" else ["answer", "close"]
    second_ask = {"/api/ask?repo=acme%2Fapp&id=C2": {
        "status": 200, "body": {"id": "C2", "author": "grok-bot", "created_at": "2026-11-30T10:00:00Z",
                                "url": COMMENT_URL, "text": "", "truncated": False, "parsed": QUESTION}}}
    out = _flow(tmp_path, snapshot, SESSION | _ask(QUESTION) | second_ask, [
        _pick("W-1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Old wait note."],
        ["poll", moved], ["settle", None],
        ["focus", NOTE_BAR], ["value", None],
    ])
    assert [step["value"] for step in out["steps"] if "value" in step] == [""]


SINGLE_CHOICE_Q = {"kind": "questions", "questions": [
    {"text": "Which store?", "options": ["sqlite", "postgres"], "default": "sqlite", "tag": "product"},
]}
MULTI_NO_DEFAULT_QS = {"kind": "questions", "questions": [
    {"text": "Which store?", "options": ["sqlite", "postgres"], "default": None, "tag": "product"},
    {"text": "Ship behind a flag?", "options": ["yes", "no"], "default": None, "tag": "product"},
    {"text": "Which region?", "options": ["us-east", "eu-west"], "default": None, "tag": "product"},
]}
MULTI_DEFAULT_QS = {"kind": "questions", "questions": [
    {"text": "Which store?", "options": ["sqlite", "postgres"], "default": "sqlite", "tag": "product"},
    {"text": "Ship behind a flag?", "options": ["yes", "no"], "default": "no", "tag": "product"},
]}
MULTI_PARTIAL_DEFAULT_QS = {"kind": "questions", "questions": [
    {"text": "Which store?", "options": ["sqlite", "postgres"], "default": "sqlite", "tag": "product"},
    {"text": "Ship behind a flag?", "options": ["yes", "no"], "default": None, "tag": "product"},
]}


CARD_SNAP = ["snap", ["in-card", "in-toast"]]


def _choice_buttons(html: str) -> list[tuple[str, str]]:
    return [(attrs, htmllib.unescape(text)) for attrs, text in re.findall(
        r'<button class="in-q-choice"([^>]*)>([^<]*)</button>', html)]


@needs_node
def test_each_choice_is_a_button_with_the_default_marked(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    out = _card(tmp_path / "in", snapshot, SESSION | _ask(SINGLE_CHOICE_Q))
    buttons = _choice_buttons(out["html"]["in-card"])
    assert [text for _, text in buttons] == ["sqlite", "postgres"]
    assert all('data-q="0"' in attrs for attrs, _ in buttons)
    assert "data-default" in buttons[0][0] and "data-default" not in buttons[1][0]
    assert "(default)" in out["text"]["in-card"]

    extra_default = {"kind": "questions", "questions": [
        {"text": "Which store?", "options": ["postgres"], "default": "sqlite", "tag": "product"},
    ]}
    out_extra = _card(tmp_path / "extra", snapshot, SESSION | _ask(extra_default))
    extra_buttons = _choice_buttons(out_extra["html"]["in-card"])
    assert [text for _, text in extra_buttons] == ["postgres", "sqlite"]
    assert "data-default" not in extra_buttons[0][0] and "data-default" in extra_buttons[1][0]

    signed_out = _card(tmp_path / "out", snapshot, SIGNED_OUT | _ask(SINGLE_CHOICE_Q))
    assert _choice_buttons(signed_out["html"]["in-card"]) == []

    no_answer = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("close",)))
    non_answerable = _card(tmp_path / "no-ans", no_answer, SESSION | _ask(SINGLE_CHOICE_Q))
    assert _choice_buttons(non_answerable["html"]["in-card"]) == []


@needs_node
def test_a_single_question_choice_queues_an_answer_through_undo(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(SINGLE_CHOICE_Q) | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}, "hold": True}}
    out = _card(tmp_path, snapshot, api, [
        ["button", "postgres"], ["acted", None], CARD_SNAP,
        ["button", "Send now"], ["acted", None], ["force", "sqlite"],
        ["release", None],
    ])
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 1]
    assert [step["disabled"] for step in out["steps"] if step.get("force") == "sqlite"] == [True]
    assert "Answer on app#W-1 (PR #7) sends in 5 seconds." in _card_snaps(out)[0]["in-toast"]
    assert [post for post in out["posts"] if post["url"] == ACT_URL] == [{"url": ACT_URL, "body": {
        "repo": "acme/app", "ticket_id": "W-1", "action": "answer", "expect_state": "waiting-max",
        "expect_why": "question", "expect_comment_id": "C1",
        "words": "**Question**\nWhich store?\n\n**Answer**\npostgres",
    }}]


@needs_node
def test_the_note_bar_is_the_answers_last_paragraph_and_undo_restores_only_the_note(
    tmp_path: Path, seeded: dict
) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(SINGLE_CHOICE_Q) | POSTS
    sent = _card(tmp_path / "send", snapshot, api, [
        ["focus", NOTE_BAR], ["type", "Keep migrations small."],
        ["button", "postgres"], ["button", "Send now"],
    ])
    (post,) = [post for post in sent["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == "**Question**\nWhich store?\n\n**Answer**\npostgres\n\nKeep migrations small."

    undone = _card(tmp_path / "undo", snapshot, api, [
        ["focus", NOTE_BAR], ["type", "Keep migrations small."],
        ["button", "postgres"], ["button", "Undo"],
        ["focus", NOTE_BAR], ["value", None], ["timers", None],
    ])
    assert [post for post in undone["posts"] if post["url"] == ACT_URL] == []
    assert [step["value"] for step in undone["steps"] if "value" in step] == ["Keep migrations small."]

    blank_undone = _card(tmp_path / "blank", snapshot, api, [
        ["button", "postgres"], ["button", "Undo"],
        ["focus", NOTE_BAR], ["value", None], ["timers", None],
    ])
    assert [post for post in blank_undone["posts"] if post["url"] == ACT_URL] == []
    assert [step["value"] for step in blank_undone["steps"] if "value" in step] == [""]


@needs_node
def test_multi_question_picks_post_one_consolidated_answer(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(MULTI_NO_DEFAULT_QS) | POSTS
    out = _card(tmp_path, snapshot, api, [
        CARD_SNAP, ["force", "Post answers"], ["acted", None],
        ["focus", NOTE_BAR], ["type", "Keep it small."],
        ["button", "sqlite"], ["button", "us-east"], ["button", "eu-west"],
        ["button", "Post answers"], ["acted", None], CARD_SNAP,
        ["button", "Send now"], ["acted", None],
    ])
    initial, held = _card_snaps(out)
    assert "Accept all defaults" not in initial["in-card"]
    assert [step["disabled"] for step in out["steps"] if step.get("force") == "Post answers"] == [True]
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 0, 1]
    assert "Answer on app#W-1 (PR #7) sends in 5 seconds." in held["in-toast"]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["action"] == "answer"
    assert post["body"]["words"] == (
        "**Question**\nWhich store?\n\n**Answer**\nsqlite\n\n"
        "**Question**\nWhich region?\n\n**Answer**\neu-west\n\nKeep it small."
    )


@needs_node
def test_accept_all_defaults_fills_unpicked_and_queues(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(MULTI_DEFAULT_QS) | POSTS
    out = _card(tmp_path, snapshot, api, [
        ["button", "yes"],
        ["focus", NOTE_BAR], ["type", "Keep it small."],
        ["button", "Accept all defaults"], ["acted", None], CARD_SNAP,
        ["button", "Send now"], ["acted", None],
    ])
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 1]
    assert "Answer on app#W-1 (PR #7) sends in 5 seconds." in _card_snaps(out)[0]["in-toast"]
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == (
        "**Question**\nWhich store?\n\n**Answer**\nsqlite\n\n"
        "**Question**\nShip behind a flag?\n\n**Answer**\nyes\n\nKeep it small."
    )


@needs_node
def test_accept_all_defaults_waits_while_a_question_has_no_default(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    api = SESSION | _ask(MULTI_PARTIAL_DEFAULT_QS) | POSTS
    out = _card(tmp_path, snapshot, api, [
        ["button", "Accept all defaults"], ["acted", None], CARD_SNAP,
        ["button", "yes"], ["button", "Post answers"], ["button", "Send now"], ["acted", None],
    ])
    filled = _card_snaps(out)[0]
    assert [step["acted"] for step in out["steps"] if "acted" in step] == [0, 1]
    assert filled["in-toast"] == ""
    buttons = _choice_buttons(filled["in-card"])
    assert dict((text, 'aria-pressed="true"' in attrs) for attrs, text in buttons) == {
        "sqlite": True, "postgres": False, "yes": False, "no": False,
    }
    (post,) = [post for post in out["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == (
        "**Question**\nWhich store?\n\n**Answer**\nsqlite\n\n"
        "**Question**\nShip behind a flag?\n\n**Answer**\nyes"
    )


def _pressed_choices(html: str) -> list[str]:
    return [text for attrs, text in _choice_buttons(html) if 'aria-pressed="true"' in attrs]


@needs_node
def test_choices_and_answer_buttons_lock_while_held_and_unlock_on_undo(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))

    repro = _card(tmp_path / "repro", snapshot, SESSION | _ask(MULTI_NO_DEFAULT_QS) | POSTS, [
        ["button", "sqlite"], ["button", "Post answers"], CARD_SNAP,
        ["force", "postgres"], ["force", "Post answers"], CARD_SNAP,
        ["button", "Send now"], ["acted", None], CARD_SNAP,
    ])
    assert [step["disabled"] for step in repro["steps"] if "force" in step] == [True, True]
    assert [_pressed_choices(snap["in-card"]) for snap in _card_snaps(repro)] == [["sqlite"], ["sqlite"], ["sqlite"]]
    (post,) = [post for post in repro["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == "**Question**\nWhich store?\n\n**Answer**\nsqlite"

    undone = _card(tmp_path / "undo", snapshot, SESSION | _ask(MULTI_DEFAULT_QS) | POSTS, [
        ["button", "sqlite"], ["button", "Post answers"],
        ["force", "postgres"], ["force", "Post answers"], ["force", "Accept all defaults"], CARD_SNAP,
        ["button", "Undo"],
        ["button", "postgres"], ["button", "Post answers"], ["button", "Send now"], ["acted", None],
    ])
    assert [step["disabled"] for step in undone["steps"] if "force" in step] == [True, True, True]
    assert _pressed_choices(_card_snaps(undone)[0]["in-card"]) == ["sqlite"]
    (post,) = [post for post in undone["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == "**Question**\nWhich store?\n\n**Answer**\npostgres"

    single = _card(tmp_path / "single", snapshot, SESSION | _ask(SINGLE_CHOICE_Q) | POSTS, [
        ["button", "postgres"],
        ["force", "sqlite"], ["force", "postgres"],
        ["button", "Undo"],
        ["button", "sqlite"], ["button", "Send now"], ["acted", None],
    ])
    assert [step["disabled"] for step in single["steps"] if "force" in step] == [True, True]
    (post,) = [post for post in single["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == "**Question**\nWhich store?\n\n**Answer**\nsqlite"


@needs_node
def test_custom_reply_while_picks_exist_hides_unposted_picks_and_locks_choices(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", actions=("answer", "close")))
    out = _card(tmp_path / "undo", snapshot, SESSION | _ask(MULTI_NO_DEFAULT_QS) | POSTS, [
        ["button", "sqlite"], CARD_SNAP,
        ["focus", NOTE_BAR], ["type", "Pause for now."],
        ["press", ["data-act", "answer"]], CARD_SNAP,
        ["force", "postgres"], ["force", "Post answers"],
        ["button", "Undo"], CARD_SNAP,
        ["focus", NOTE_BAR], ["value", None],
    ])
    before, held, after_undo = _card_snaps(out)
    assert _pressed_choices(before["in-card"]) == ["sqlite"]
    assert _pressed_choices(held["in-card"]) == []
    assert [step["disabled"] for step in out["steps"] if "force" in step] == [True, True]
    assert _pressed_choices(after_undo["in-card"]) == ["sqlite"]
    assert [step["value"] for step in out["steps"] if "value" in step] == ["Pause for now."]

    sent = _card(tmp_path / "send", snapshot, SESSION | _ask(MULTI_NO_DEFAULT_QS) | POSTS, [
        ["button", "sqlite"],
        ["focus", NOTE_BAR], ["type", "Pause for now."],
        ["press", ["data-act", "answer"]], ["button", "Send now"], ["acted", None], CARD_SNAP,
    ])
    assert _pressed_choices(_card_snaps(sent)[0]["in-card"]) == []
    (post,) = [post for post in sent["posts"] if post["url"] == ACT_URL]
    assert post["body"]["words"] == "Pause for now."


@needs_node
def test_stale_held_answer_dropped_on_poll_unlocks_new_wait_choices(tmp_path: Path, seeded: dict) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "question", comment_id="C1", actions=("answer", "close")))
    moved = _bumped(snapshot)
    moved["tickets"][0]["wait"] = {"why": "question", "comment_id": "C1", "detail": "updated"}
    out = _card(tmp_path, snapshot, SESSION | _ask(MULTI_NO_DEFAULT_QS) | POSTS, [
        ["button", "sqlite"], ["button", "Post answers"],
        ["poll", moved], ["settle", None], CARD_SNAP,
        ["button", "postgres"], CARD_SNAP,
    ])
    after_poll, after_pick = _card_snaps(out)
    assert after_poll["in-toast"] == ""
    assert _pressed_choices(after_poll["in-card"]) == []
    assert _pressed_choices(after_pick["in-card"]) == ["postgres"]


PACKET_KEY = "acme/app#W-1"
HISTORY = {"state": "waiting-max", "round": 2, "round_cap": 3, "hops": 4, "retries": 1,
           "ci": {"check": "pytest", "status": "completed", "conclusion": "failure"},
           "qa": {"result": "fail", "passed": 5, "total": 6, "evidence": None},
           "spend": {"jobs": 7, "tokens_in": 1000, "tokens_out": 200, "cost_usd": 1.25},
           "blocks": ["acme/app#9", "acme/app#10"], "latest_job": None}
READY_BRIEF = {"tldr": "The builder asks which store to use.", "decision_prompt": "Pick sqlite or postgres.",
               "why_it_matters": "The schema migration depends on it.", "recommendation": {"kind": "none"},
               "choices": [], "status": "ready", "updated_at": 1}
PACKET_QUESTIONS = {"questions": [{"text": "Which store?", "options": ["sqlite", "postgres"], "default": "sqlite"}],
                    "asked_on": "github"}


def _packet_row(seeded: dict, why: str = "question", actions: tuple[str, ...] = ("answer", "close")) -> dict:
    return dict(_waiting(seeded["tickets"][0], why, actions=actions), record=PACKET_KEY)


def _inbox_json(row: dict, *, substance: dict | None = None, brief: dict | None = READY_BRIEF,
                wait_key: str | None = None) -> dict:
    wait = row["wait"]
    packet = {"wait_key": wait_key or "|".join([row["state"], wait["why"], wait["comment_id"] or "", wait["detail"] or ""]),
              "repo": row["repo"], "ticket_id": row["ticket_id"], "tracker": "github", "why": wait["why"],
              "history": HISTORY, "substance": PACKET_QUESTIONS if substance is None else substance, "brief": brief}
    body = {"schema": 1, "generated_at_epoch": 1, "tickets": {row["record"]: packet}}
    return {"inbox.json": {"status": 200, "body": body}}


def _asks(out: dict) -> list[str]:
    return [call for call in out["api"] if call.startswith("/api/ask")]


@needs_node
def test_inbox_fetches_inbox_json_with_status(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded)
    snapshot = _sole(seeded, row)
    out = _card(tmp_path, snapshot, SESSION | _inbox_json(row), [["poll", snapshot], ["poll", _bumped(snapshot)]])
    assert out["fetches"] == 3
    assert out["inbox"] == 2


@needs_node
def test_packet_renders_tldr_history_and_decision_prompt(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded)
    out = _card(tmp_path, _sole(seeded, row), SESSION | _inbox_json(row))
    card, html = out["text"]["in-card"], out["html"]["in-card"]
    for shown in (READY_BRIEF["tldr"], READY_BRIEF["decision_prompt"], READY_BRIEF["why_it_matters"],
                  "waiting-max", "2/3", "4 hops", "1 retry", "pytest failure", "QA 5/6", "$1.25", "7 jobs",
                  "blocks 2", "Which store?"):
        assert shown in card, shown
    assert html.index('class="in-tldr"') < html.index('class="in-ask"')
    assert html.index('class="in-history"') < html.index('class="in-ask"')
    assert "summarizing" not in card


@needs_node
def test_packet_skips_api_ask(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    snapshot = _sole(seeded, row)
    out = _card(tmp_path, snapshot, SESSION | _inbox_json(row, substance={"stuck_reason": "lease lost"}) | _ask({}),
                [PICK, ["settle", None], ["poll", _bumped(snapshot)], PICK, ["settle", None]])
    assert _asks(out) == []
    assert READY_BRIEF["tldr"] in out["text"]["in-card"]
    assert "Reading the ask" not in out["text"]["in-card"]


@needs_node
@pytest.mark.parametrize("case", ["no-inbox-json", "stale-wait-key"])
def test_without_a_matching_packet_the_card_reads_the_ask(tmp_path: Path, seeded: dict, case: str) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    packets = _inbox_json(row, wait_key="waiting-max|stuck|C0|") if case == "stale-wait-key" else {}
    text = "<!-- orch:v1 kind=stuck from=grok-bot -->\nThe build step failed twice."
    out = _card(tmp_path, _sole(seeded, row), SESSION | packets | _ask({}, text))
    assert _asks(out) == [ASK_URL]
    assert "The build step failed twice." in out["text"]["in-card"]
    assert 'class="in-tldr"' not in out["html"]["in-card"]
    assert 'class="in-history"' not in out["html"]["in-card"]


@needs_node
@pytest.mark.parametrize("brief", [None, dict(READY_BRIEF, status="pending")])
def test_packet_without_brief_shows_deterministic_summary(tmp_path: Path, seeded: dict, brief: dict | None) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    out = _card(tmp_path, _sole(seeded, row),
                SESSION | _inbox_json(row, substance={"stuck_reason": "The lease was lost twice."}, brief=brief))
    card, html = out["text"]["in-card"], out["html"]["in-card"]
    assert "The lease was lost twice." in card
    assert '<span class="in-summarizing" role="status">summarizing…</span>' in html
    assert "2/3" in card
    assert 'class="in-tldr"' not in html and READY_BRIEF["tldr"] not in card
    assert _asks(out) == []


def test_inbox_css_styles_summarizing_on_desktop_and_phone() -> None:
    css = inbox.CSS
    phone = css.index("@media (max-width:600px){", css.index(".in-summarizing"))
    assert ".in-summarizing" in css[:phone]
    assert ".in-summarizing" in css[phone:]
    for name in (".in-tldr", ".in-decide", ".in-why", ".in-history"):
        assert name in css, name


@needs_node
@pytest.mark.parametrize(("why", "substance", "summary"), [
    ("capped", {"finding_ids": [], "qa_failed": [], "engine_outcome": None}, "title capped"),
    ("repeat-stop", {"stop": "repeat", "finding_ids": ["f-1"], "qa_failed": []}, "repeat · findings f-1"),
    ("blocked", {"finding_ids": [], "qa_failed": ["f-2"], "engine_outcome": None}, "QA failed f-2"),
])
def test_summary_reports_qa_failure_only_when_qa_failed_lists_findings(
        tmp_path: Path, seeded: dict, why: str, substance: dict, summary: str) -> None:
    row = _packet_row(seeded, why, ("retry", "close"))
    row["wait"]["detail"] = row["title"]
    out = _card(tmp_path, _sole(seeded, row), SESSION | _inbox_json(row, substance=substance, brief=None))
    shown = re.search(r'<p class="in-tldr-plain">([^<]*)<span', out["html"]["in-card"]).group(1)
    assert htmllib.unescape(shown) == summary


ACTION_REC_BRIEF = {
    "tldr": "Build job lost its lease on pc after tests passed.",
    "decision_prompt": "Requeue the build or close PR #7.",
    "why_it_matters": "Two downstream tickets wait on this branch.",
    "recommended": {"kind": "action", "id": "retry", "reason": "Lease loss is transient; requeue recovers cleanly."},
    "choices": [],
    "action_context": {
        "retry": "Starts a fresh build run on PR #7.",
        "close": "Closes PR #7 without merging.",
    },
    "confidence": "high",
    "status": "ready",
    "updated_at": 2,
}

CHOICE_REC_BRIEF = {
    "tldr": "The builder asks which store to use for local dev.",
    "decision_prompt": "Pick SQLite or Postgres.",
    "why_it_matters": "The migration layout depends on the choice.",
    "recommended": {"kind": "choice", "id": "Use SQLite", "reason": "Avoids adding a database service."},
    "choices": [
        {
            "label": "Use SQLite",
            "detail": "Single-file local DB with zero setup.",
            "reply_text": "Use SQLite for local storage.",
            "is_default": True,
        },
        {
            "label": "Use Postgres",
            "detail": "",
            "reply_text": "Use Postgres for production parity.",
            "is_default": False,
        },
    ],
    "action_context": {"answer": "Posts your custom reply instead of a preset."},
    "confidence": "medium",
    "status": "ready",
    "updated_at": 2,
}

NEUTRAL_BRIEF = {
    **CHOICE_REC_BRIEF,
    "recommended": None,
    "choices": [{**choice, "is_default": False} for choice in CHOICE_REC_BRIEF["choices"]],
}


@needs_node
@pytest.mark.parametrize("session", [SESSION, SIGNED_OUT], ids=["signed-in", "signed-out"])
def test_brief_recommended_renders_badge_rationale_and_highlights_action(
        tmp_path: Path, seeded: dict, session: dict) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    out = _card(tmp_path, _sole(seeded, row),
                session | _inbox_json(row, substance={"stuck_reason": "lease lost"}, brief=ACTION_REC_BRIEF))
    html = out["html"]["in-card"]
    assert 'class="in-packet" data-recommended="action"' in html
    assert ('<p class="in-rec" data-rec-kind="action" data-rec-id="retry">'
            '<span class="in-rec-badge">Recommended</span>'
            '<span class="in-rec-reason">Lease loss is transient; requeue recovers cleanly.</span></p>') in html
    assert out["tiles"] == [
        ("Requeue", "Starts a fresh build run on PR #7."),
        ("Close", "Closes PR #7 without merging."),
    ]
    rec_tiles = re.findall(r'<(?:button|div) class="in-opt"[^>]*data-recommended="true"[^>]*>(.*?)</(?:button|div)>', html)
    assert len(rec_tiles) == 1
    assert '<b class="in-opt-name">Requeue</b>' in rec_tiles[0]
    assert '<span class="in-rec-badge">Recommended</span>' in rec_tiles[0]


@needs_node
def test_brief_action_context_resolves_underscored_keys_and_falls_back_when_blank(
        tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "repeat-stop", ("another-round", "overrule", "close"))
    brief = {
        **ACTION_REC_BRIEF,
        "recommended": {"kind": "action", "id": "another-round", "reason": "One focused fix clears F1."},
        "action_context": {"another_round": "Runs round 3 focusing on F1.", "close": ""},
    }
    out = _card(tmp_path, _sole(seeded, row),
                SESSION | _inbox_json(row, substance={"stop": "repeat", "finding_ids": ["F1"]}, brief=brief))
    assert out["tiles"] == [
        ("Another round", "Runs round 3 focusing on F1."),
        ("Overrule the finding", inbox.OPTIONS["overrule"].consequence),
        ("Close", inbox.OPTIONS["close"].consequence),
    ]
    assert 'data-act="another-round" data-recommended="true"' in out["html"]["in-card"]


@needs_node
def test_brief_without_recommended_renders_neutral_without_badge(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "question", ("answer", "close"))
    out = _card(tmp_path, _sole(seeded, row), SESSION | _inbox_json(row, brief=NEUTRAL_BRIEF))
    html = out["html"]["in-card"]
    assert 'class="in-packet" data-recommended="none"' in html
    assert 'class="in-rec"' not in html
    assert 'class="in-rec-badge"' not in html
    assert 'data-recommended="true"' not in html


@needs_node
def test_brief_synthesized_choices_render_preview_and_highlight_recommended_choice(
        tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "question", ("answer", "close"))
    out = _card(tmp_path, _sole(seeded, row), SESSION | _inbox_json(row, brief=CHOICE_REC_BRIEF))
    html = out["html"]["in-card"]
    assert 'class="in-packet" data-recommended="choice"' in html
    assert 'Avoids adding a database service.' in out["text"]["in-card"]
    previews = [htmllib.unescape(p) for p in re.findall(r'<code class="in-choice-preview">([^<]*)</code>', html)]
    assert previews == ["Use SQLite for local storage.", "Use Postgres for production parity."]
    details = [htmllib.unescape(d) for d in re.findall(r'<span class="in-choice-detail">([^<]*)</span>', html)]
    assert details == ["Single-file local DB with zero setup."]
    rec_choices = re.findall(r'<button class="in-choice"[^>]*data-recommended="true"[^>]*>(.*?)</button>', html)
    assert len(rec_choices) == 1
    assert '<b class="in-choice-label">Use SQLite</b>' in rec_choices[0]
    assert '<span class="in-rec-badge">Recommended</span>' in rec_choices[0]
    assert 'class="in-opt"' in html
    assert not re.search(r'<button class="in-opt"[^>]*data-recommended="true"', html)


@needs_node
@pytest.mark.parametrize("note", ["", "Keep migrations backwards-compatible."], ids=["plain", "with-note"])
def test_clicking_synthesized_choice_queues_undo_toast_and_posts_reply(
        tmp_path: Path, seeded: dict, note: str) -> None:
    row = _packet_row(seeded, "question", ("answer", "close"))
    api = SESSION | _inbox_json(row, brief=CHOICE_REC_BRIEF) | {
        ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}},
    }
    draft = [["focus", NOTE_BAR], ["type", note]] if note else []
    out = _card(tmp_path / "send", _sole(seeded, row), api, [
        *draft,
        ["press", ["data-choice", "0"]],
        ["settle", None],
        ["acted", None],
        ["snap", ["in-toast"]],
        ["button", "Send now"],
        ["settle", None],
    ])
    assert {"acted": 0} in out["steps"]
    (toast_snap,) = [step["snap"]["in-toast"] for step in out["steps"] if "snap" in step]
    assert "Answer on app#W-1 (PR #7) sends in 5 seconds." in htmllib.unescape(toast_snap)
    assert "Undo" in toast_snap
    expected_words = "Use SQLite for local storage." + (f"\n\n{note}" if note else "")
    assert out["posts"] == [{
        "url": ACT_URL,
        "body": {
            "repo": "acme/app",
            "ticket_id": "W-1",
            "action": "answer",
            "expect_state": "waiting-max",
            "expect_why": "question",
            "words": expected_words,
            "expect_comment_id": "C1",
        },
    }]

    undone = _card(tmp_path / "undo", _sole(seeded, row), api, [
        *draft,
        ["press", ["data-choice", "0"]],
        ["settle", None],
        ["button", "Undo"],
        ["settle", None],
        ["focus", NOTE_BAR],
        ["value", None],
        ["timers", None],
    ])
    assert undone["posts"] == []
    assert {"value": note} in undone["steps"]


@needs_node
def test_live_brief_swap_preserves_drafted_note_and_note_focus(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    snapshot = _sole(seeded, row)
    pending = _inbox_json(row, substance={"stuck_reason": "The lease was lost twice."}, brief=None)
    ready = _inbox_json(row, substance={"stuck_reason": "The lease was lost twice."}, brief=ACTION_REC_BRIEF)
    out = _card(tmp_path, snapshot, SESSION | pending, [
        ["snap", ["in-card"]],
        ["focus", NOTE_BAR],
        ["type", "Check CI logs first."],
        ["answer", ready],
        ["poll", _bumped(snapshot)],
        ["settle", None],
        ["focused", "data-note"],
        ["value", None],
    ])
    (before,) = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert 'class="in-summarizing"' in before
    assert ACTION_REC_BRIEF["tldr"] not in before
    after_html, after_text = out["html"]["in-card"], out["text"]["in-card"]
    assert "summarizing" not in after_text
    assert ACTION_REC_BRIEF["tldr"] in after_text
    assert 'class="in-rec"' in after_html
    assert out["tiles"] == [
        ("Requeue", "Starts a fresh build run on PR #7."),
        ("Close", "Closes PR #7 without merging."),
    ]
    assert {"focused": ["input", "bar"]} in out["steps"]
    assert {"value": "Check CI logs first."} in out["steps"]


@needs_node
@pytest.mark.parametrize(("target", "attr", "expected"), [
    (["data-act", "retry"], "data-act", ["button", "retry"]),
    (["data-key", "acme/app#W-1"], "data-key", ["li", "acme/app#W-1"]),
], ids=["option-button", "list-row"])
def test_live_brief_swap_preserves_non_note_focus_and_draft(
        tmp_path: Path, seeded: dict, target: list[str], attr: str, expected: list[str]) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    snapshot = _sole(seeded, row)
    pending = _inbox_json(row, substance={"stuck_reason": "The lease was lost twice."}, brief=None)
    ready = _inbox_json(row, substance={"stuck_reason": "The lease was lost twice."}, brief=ACTION_REC_BRIEF)
    out = _card(tmp_path, snapshot, SESSION | pending, [
        ["focus", NOTE_BAR],
        ["type", "Keep this draft."],
        ["focus", target],
        ["answer", ready],
        ["poll", _bumped(snapshot)],
        ["settle", None],
        ["focused", attr],
        ["focus", NOTE_BAR],
        ["value", None],
    ])
    assert "summarizing" not in out["text"]["in-card"]
    assert ACTION_REC_BRIEF["tldr"] in out["text"]["in-card"]
    assert {"focused": expected} in out["steps"]
    assert {"value": "Keep this draft."} in out["steps"]


@needs_node
def test_live_brief_swap_inserts_synthesized_choices_and_posts_with_preserved_draft(
        tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "question", ("answer", "close"))
    snapshot = _sole(seeded, row)
    pending = _inbox_json(row, brief=None)
    ready = _inbox_json(row, brief=CHOICE_REC_BRIEF)
    api = SESSION | pending | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}}}
    out = _card(tmp_path, snapshot, api, [
        ["focus", NOTE_BAR],
        ["type", "Keep indexes minimal."],
        ["answer", ready],
        ["poll", _bumped(snapshot)],
        ["settle", None],
        ["focused", "data-note"],
        ["press", ["data-choice", "0"]],
        ["settle", None],
        ["button", "Send now"],
        ["settle", None],
    ])
    assert {"focused": ["input", "bar"]} in out["steps"]
    assert out["posts"] == [{
        "url": ACT_URL,
        "body": {
            "repo": "acme/app",
            "ticket_id": "W-1",
            "action": "answer",
            "expect_state": "waiting-max",
            "expect_why": "question",
            "words": "Use SQLite for local storage.\n\nKeep indexes minimal.",
            "expect_comment_id": "C1",
        },
    }]


def test_inbox_css_styles_recommendation_and_choices_on_desktop_and_phone() -> None:
    css = inbox.CSS
    phone = css.index("@media (max-width:600px){", css.index(".in-summarizing"))
    for name in (".in-rec", ".in-rec-badge", ".in-rec-reason", '.in-opt[data-recommended="true"]',
                 ".in-choices", ".in-choice", ".in-choice-preview"):
        assert name in css[:phone], name
    assert ".in-choice" in css[phone:]


DRILL_HARNESS = INBOX_HARNESS.replace(
    "eval(script);",
    "const store = Object.assign({}, (evalsAnswer || {}).storage);\n"
    "global.localStorage = {getItem: k => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }};\n"
    "eval(script);",
).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'toggle') {\n"
    "      const node = find(body, n => n.tagName === 'details');\n"
    "      if (arg) node.attrs.open = ''; else delete node.attrs.open;\n"
    "      fire(node, 'toggle');\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'poll') {",
    1,
).replace("process.stdout.write(JSON.stringify({api: apiCalls,", "process.stdout.write(JSON.stringify({storage: store, api: apiCalls,")
DRILL_OPEN = "in-drill-open"
DRILL_TEXT = "<!-- orch:v1 kind=stop from=grok-bot -->\nThe reviewer blocked F1 again in round 3.\nFull reasoning follows."
DRILL_QUOTES = [{"speaker": "The reviewer, round 2", "link": VERDICT_URL, "text": "F1 still blocks."},
                {"speaker": "The builder, round 3", "link": COMMENT_URL, "text": "F1 is fixed at the new head."}]
JOB_ID = "0123abcd" + "e" * 24
RUN_HALVES = ["a" * 16, "b" * 16]


def _drill(tmp_path: Path, snapshot: dict, api: dict, actions: list | None = None, tickets: dict | None = None) -> dict:
    return run_harness(tmp_path, DRILL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                       ["in-list", "in-card", "in-toast"], [["settle", None], PICK, ["settle", None]] + (actions or []),
                       tickets=json.dumps(tickets), evals=api)


def _drill_html(card: str) -> str:
    return card[card.index('<details class="in-drill"'):card.index("</details>") + len("</details>")]


def _drill_wait(row: dict) -> str:
    wait = row["wait"]
    return "|".join([f"{row['repo'].lower()}#{row['ticket_id']}", row["state"], wait["why"], wait["comment_id"] or "",
                     wait["detail"] or ""])


def _drill_store(*rows: dict) -> dict:
    return {DRILL_OPEN: json.dumps({_drill_wait(row): 1 for row in rows}, separators=(",", ":"))}


def _with_history(api: dict, **history: object) -> dict:
    api = copy.deepcopy(api)
    (packet,) = api["inbox.json"]["body"]["tickets"].values()
    packet["history"] = dict(packet["history"], **history)
    return api


@needs_node
def test_drill_down_is_collapsed_below_the_options_and_reads_the_ask_only_when_opened(
        tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "repeat-stop", ("another-round", "close"))
    api = SESSION | _inbox_json(row, substance={"stop": "repeat", "finding_ids": ["F1"]}) | _ask(
        {"kind": "stop", "opening": OPENING, "quotes": DRILL_QUOTES, "options": []}, DRILL_TEXT)
    out = _drill(tmp_path, _sole(seeded, row), api, [["snap", ["in-card"]], ["toggle", True], ["settle", None]])
    (closed,) = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert '<details class="in-drill">' in closed
    assert closed.index('class="in-opt') < closed.index('class="in-drill"')
    assert 'class="in-raw"' not in closed
    assert _asks(out) == [ASK_URL]
    drill = _drill_html(out["html"]["in-card"])
    assert drill.startswith('<details class="in-drill" open="">')
    assert '<pre class="in-raw">' + htmllib.escape(DRILL_TEXT) in drill
    text = out["text"]["in-card"]
    for quote in DRILL_QUOTES:
        assert quote["speaker"] in text and quote["text"] in text
    assert f'href="{VERDICT_URL}"' in drill
    assert out["storage"] == _drill_store(row)


@needs_node
def test_drill_down_open_state_persists_across_refreshes(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "repeat-stop", ("another-round", "close"))
    snapshot = _sole(seeded, row)
    api = SESSION | _inbox_json(row, substance={"stop": "repeat"}) | _ask({}, DRILL_TEXT) | {
        "storage": _drill_store(row)}
    out = _drill(tmp_path, snapshot, api, [["poll", _bumped(snapshot)], ["settle", None]])
    assert _drill_html(out["html"]["in-card"]).startswith('<details class="in-drill" open="">')
    assert "Full reasoning follows." in out["text"]["in-card"]
    assert _asks(out) == [ASK_URL]
    closed = _drill(tmp_path / "closed", snapshot, api, [["toggle", False], ["poll", _bumped(snapshot)],
                                                         ["settle", None]])
    assert closed["storage"] == _drill_store()
    assert _drill_html(closed["html"]["in-card"]).startswith('<details class="in-drill">')


@needs_node
def test_drill_down_open_state_is_per_wait_and_reads_only_the_opened_wait(tmp_path: Path, seeded: dict) -> None:
    rows = [dict(_waiting(seeded["tickets"][0], "repeat-stop", comment_id=f"C{n}", ticket_id=f"W-{n}",
                          actions=("another-round", "close")), record=f"acme/app#W-{n}") for n in (1, 2)]
    packets = {}
    for row in rows:
        packets |= _inbox_json(row, substance={"stop": "repeat"})["inbox.json"]["body"]["tickets"]
    asks = {f"/api/ask?repo=acme%2Fapp&id=C{n}": {"status": 200, "body": {
        "id": f"C{n}", "author": "grok-bot", "created_at": "2026-11-30T10:00:00Z", "url": COMMENT_URL,
        "text": f"raw text of W-{n}", "truncated": False, "parsed": {}}} for n in (1, 2)}
    api = SESSION | asks | {"inbox.json": {"status": 200, "body": {
        "schema": 1, "generated_at_epoch": 1, "tickets": packets}}}
    snapshot = _with_rows(seeded, rows)
    out = _drill(tmp_path, snapshot, api, [["toggle", True], ["settle", None], PICK_W2, ["settle", None],
                                           ["snap", ["in-card"]], PICK, ["settle", None]])
    assert _asks(out) == ["/api/ask?repo=acme%2Fapp&id=C1"]
    assert out["storage"] == _drill_store(rows[0])
    (second,) = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert _drill_html(second).startswith('<details class="in-drill">')
    assert "raw text of W-2" not in second
    assert _drill_html(out["html"]["in-card"]).startswith('<details class="in-drill" open="">')
    assert "raw text of W-1" in out["text"]["in-card"]
    reopened = _drill(tmp_path / "reopened", snapshot, api | {"storage": _drill_store(rows[1])},
                      [PICK_W2, ["settle", None]])
    assert _asks(reopened) == ["/api/ask?repo=acme%2Fapp&id=C2"]
    assert _drill_html(reopened["html"]["in-card"]).startswith('<details class="in-drill" open="">')


@needs_node
def test_drill_down_shows_the_visual_qa_result_media_count_and_run_link(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "visual-qa-review", ("ok", "close"))
    api = _with_history(
        SESSION | _inbox_json(row, substance={"hold_reasons": ["visual-qa"], "approver": "max", "qa": None,
                                              "media_count": 3}),
        qa={"result": "pass", "passed": 5, "total": 6, "evidence": ["/qa/runs/", *RUN_HALVES]})
    out = _drill(tmp_path, _sole(seeded, row), api)
    drill = _drill_html(out["html"]["in-card"])
    assert "QA pass · 5/6 scenarios · 3 evidence media" in drill
    assert f'<a class="in-drill-evidence" href="/qa/runs/{"".join(RUN_HALVES)}">evidence</a>' in drill
    assert _asks(out) == []


def _running(seeded: dict) -> dict:
    return dict(seeded["running"][0], job_parts=[JOB_ID[:16], JOB_ID[16:]])


def _record(row: dict, *, has_stream: bool = True) -> dict:
    job = {"job": JOB_ID[:8], "job_parts": [JOB_ID[:16], JOB_ID[16:]], "has_stream": has_stream, "finished": True}
    return {"schema": 1, "generated_at_epoch": 1, "tickets": {row["record"]: {"visits": [{"jobs": [job]}]}}}


@needs_node
@pytest.mark.parametrize("source", ["running", "records"])
@pytest.mark.parametrize("has_stream", [True, False], ids=["streamed", "no-stream"])
def test_inspect_last_run_links_to_the_ticket_page_for_the_full_job_id(
        tmp_path: Path, seeded: dict, source: str, has_stream: bool) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    snapshot = _sole(seeded, row)
    snapshot["running"] = [_running(seeded)] if source == "running" else []
    api = _with_history(SESSION | _inbox_json(row, substance={"stuck_reason": "lease lost"}),
                        latest_job={"job_id": JOB_ID[:8], "has_stream": has_stream})
    out = _drill(tmp_path, snapshot, api, tickets=_record(row, has_stream=has_stream))
    href = _e(f"{ticket_page_href(row)}&job={JOB_ID}")
    assert f'<a class="in-inspect" href="{href}">Open the run</a>' in out["html"]["in-card"]
    assert "data-drawer-job" not in out["html"]["in-card"]
    assert out["tickets"] == (1 if source == "records" else 0)


@needs_node
def test_no_inspect_link_or_records_read_without_a_latest_job(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "stuck", ("retry", "close"))
    api = _with_history(SESSION | _inbox_json(row, substance={"stuck_reason": "lease lost"}), latest_job=None)
    out = _drill(tmp_path, _sole(seeded, row), api, tickets=_record(row))
    assert "in-inspect" not in out["html"]["in-card"]
    assert "data-drawer-job" not in out["html"]["in-card"]
    assert out["tickets"] == 0


def test_inbox_css_styles_drill_down_and_inspect_on_desktop_and_phone() -> None:
    css = inbox.CSS
    phone = css.index("@media (max-width:600px){", css.index(".in-summarizing"))
    for name in (".in-inspect", ".in-drill", ".in-drill-sum", ".in-raw", ".in-quotes", ".in-drill-qa"):
        assert name in css[:phone], name
    for name in (".in-inspect", ".in-drill-sum", ".in-raw"):
        assert name in css[phone:], name


ACT_AT = "2026-01-15T20:04:00Z"
HINT = {"repo": "owner/repo", "ticket_id": "42", "at": "2026-12-07T12:00:00Z"}


def _hints(spool: Path) -> list[dict]:
    return json.loads((spool / ".nudge").read_text(encoding="utf-8"))


def _write_hints(spool: Path, hints: object) -> None:
    (spool / ".nudge").write_text(json.dumps(hints), encoding="utf-8")


def _primed(spool: Path) -> NudgeReader:
    reader = NudgeReader(spool)
    assert reader.take() == ()
    return reader


def test_posted_acts_leave_nudge_hints_newest_last(linear_act_client, fake_github, spool: Path) -> None:
    assert http_test.act(linear_act_client, "40", "approve-plan")[0] == 201
    assert http_test.act(linear_act_client, "43", "answer")[0] == 201
    assert len(fake_github.posts) == 2
    assert _hints(spool) == [
        {"repo": http_test.REPO, "ticket_id": "40", "at": ACT_AT},
        {"repo": http_test.REPO, "ticket_id": "43", "at": ACT_AT},
    ]
    assert (spool / ".nudge").stat().st_mode & 0o777 == 0o640
    assert [path.name for path in spool.iterdir()] == [".nudge"]


def test_a_spooled_linear_act_leaves_a_hint_that_settings_apply_never_lists(
    linear_act_client, spool: Path
) -> None:
    status, answer = http_test.act(linear_act_client, "AUT-7", "close")
    assert status == 202
    assert _hints(spool) == [{"repo": http_test.LINEAR_REPO, "ticket_id": "AUT-7", "at": ACT_AT}]
    assert [item.name for item in LocalSpool(spool).read().files] == [f"{answer['id']}.json"]


def test_a_nudge_hint_does_not_count_toward_the_pending_cap(linear_act_client, spool: Path) -> None:
    for _ in range(http_test.server_module.MAX_PENDING):
        assert http_test.act(linear_act_client, "AUT-7", "close")[0] == 202
    assert (spool / ".nudge").exists()
    assert http_test.act(linear_act_client, "AUT-7", "close") == (429, {"error": "busy"})


def test_a_refused_act_leaves_no_nudge_hint(linear_act_client, spool: Path) -> None:
    assert http_test.act(linear_act_client, "AUT-7", "answer") == (409, {"error": "not-applicable"})
    assert list(spool.iterdir()) == []


def test_a_nudge_hint_is_taken_once(tmp_path: Path) -> None:
    reader = _primed(tmp_path)
    _write_hints(tmp_path, [HINT, {**HINT, "repo": "Owner/Repo", "at": "later"}])
    assert reader.take() == (("owner/repo", "42"),)
    assert reader.take() == ()
    _write_hints(tmp_path, [HINT, {**HINT, "at": "again"}])
    assert reader.take() == (("owner/repo", "42"),)


def test_hints_from_before_the_poller_started_start_no_reread(tmp_path: Path) -> None:
    _write_hints(tmp_path, [HINT])
    reader = NudgeReader(tmp_path)
    assert reader.take() == ()
    assert reader.take() == ()


def _symlink(spool: Path) -> None:
    target = spool.parent / "elsewhere.json"
    target.write_text(json.dumps([HINT]), encoding="utf-8")
    (spool / ".nudge").symlink_to(target)


@pytest.mark.parametrize("plant", [
    _symlink,
    lambda spool: (spool / ".nudge").mkdir(),
    lambda spool: os.mkfifo(spool / ".nudge"),
    lambda spool: (spool / ".nudge").write_text("[{", encoding="utf-8"),
    lambda spool: _write_hints(spool, HINT),
    lambda spool: _write_hints(spool, [HINT] * 200),
    lambda spool: _write_hints(spool, [{**HINT, "repo": "owner repo"}]),
    lambda spool: _write_hints(spool, [{**HINT, "ticket_id": ""}]),
    lambda spool: _write_hints(spool, [{**HINT, "ticket_id": "1" * 65}]),
    lambda spool: _write_hints(spool, [{"repo": "owner/repo", "ticket_id": "42"}]),
    lambda spool: _write_hints(spool, [{**HINT, "at": 7}]),
    lambda spool: _write_hints(spool, ["owner/repo#42"]),
], ids=["symlink", "directory", "fifo", "bad-json", "not-a-list", "oversized", "bad-repo",
        "empty-ticket", "long-ticket", "no-at", "number-at", "not-an-object"])
def test_a_malformed_or_planted_nudge_is_ignored(tmp_path: Path, plant) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    reader = _primed(spool)
    plant(spool)
    assert reader.take() == ()


def test_the_sleep_between_cycles_ends_at_the_tick_a_hint_lands() -> None:
    now = [0.0]
    ticks: list[float] = []

    def tick(seconds: float) -> None:
        ticks.append(seconds)
        now[0] += seconds

    sleep_on_either_clock(60, wall=lambda: now[0], monotonic=lambda: now[0], sleep=tick,
                          wake=lambda: now[0] >= 3)
    assert ticks == [1.0, 1.0, 1.0]


class _NudgedDispatcher:
    def __init__(self) -> None:
        self.cycle_clock = None
        self.events: list[object] = []

    def poll_once(self, source: object) -> None:
        self.events.append("cycle")

    def poll_nudged(self, source: object, keys) -> None:
        self.events.append(("nudge", tuple(keys)))


def test_a_hint_wakes_the_poll_loop_before_the_next_full_cycle(tmp_path: Path) -> None:
    dispatcher = _NudgedDispatcher()
    reader = NudgeReader(tmp_path)

    def sleep(seconds: float, wake=None) -> None:
        if wake is not None and "nudge" not in str(dispatcher.events):
            _write_hints(tmp_path, [HINT])
        if wake is not None:
            wake()

    PollLoop(dispatcher, object(), sleep=sleep, interval_seconds=60, nudges=reader).run(
        max_polls=2, after_poll=lambda: dispatcher.events.append("push"))
    assert dispatcher.events == [
        "cycle", "push", ("nudge", (("owner/repo", "42"),)), "push", "cycle", "push",
    ]


class _StaleSource(test_dispatcher.FakeSource):
    def __init__(self, stale, fresh) -> None:
        super().__init__(stale)
        self.fresh = fresh
        self.fresh_reads: list[tuple[str, str]] = []

    def fresh_ticket(self, ref):
        self.fresh_reads.append((ref.repo, ref.ticket_id))
        return self.fresh if (ref.repo, ref.ticket_id) == ("owner/repo", "42") else None


def test_a_nudge_rereads_only_the_acted_on_ticket_and_moves_it_out_of_waiting_max(tmp_path: Path) -> None:
    helpers = test_dispatcher
    dispatcher, queue = helpers.setup(tmp_path)
    head = "a" * 40
    helpers.seed_review_job(dispatcher, queue, head)
    question = helpers.comment("questions-1", helpers.QUESTIONS, author="claude-login", created_at=1)
    answer = helpers.comment("answers-1", helpers.ANSWERS, author="grok-login", created_at=2)
    dispatcher.process(helpers.ticket(question, head=head))
    helpers.track(queue)
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES ('owner/repo', '43', 'github', 0)"
        )
    source = _StaleSource(helpers.ticket(question, head=head), helpers.ticket(question, answer, head=head))
    spool = tmp_path / "spool"
    spool.mkdir()
    reader = _primed(spool)
    _write_hints(spool, [HINT])
    seen: list[tuple[str | None, list[tuple[str, str]]]] = []

    def push() -> None:
        seen.append((helpers.workflow_state(queue), list(source.fresh_reads)))
        source.fresh_reads.clear()

    def sleep(seconds: float, wake=None) -> None:
        if wake is not None:
            wake()

    PollLoop(dispatcher, source, sleep=sleep, interval_seconds=60, nudges=reader).run(
        max_polls=2, after_poll=push)
    assert [state for state, _ in seen[:2]] == ["waiting-max", "review"]
    assert seen[1][1] == [("owner/repo", "42")]
    assert len(seen) == 3
    assert helpers.handled_outcome(queue, "answers-1") == "resumed-review"


@needs_node
def test_qa_parked_card_offers_waive_qa_and_resume_qa(tmp_path: Path, seeded: dict) -> None:
    row = _packet_row(seeded, "qa-parked", ("answer", "waive-qa", "close", "hand-off"))
    snapshot = _sole(seeded, row)
    html = render_pages(snapshot)["inbox.html"]
    assert "QA failed on its environment" in html
    out = _card(tmp_path, snapshot, SESSION | HEAD_OK | _inbox_json(row, substance={"head": HEAD}, brief=None))
    assert '<span class="in-chip stop">QA parked</span>' in out["html"]["in-card"]
    assert f"QA failed on its environment at {HEAD[:7]}." in out["text"]["in-card"]
    assert _acts(out["html"]["in-card"]) == [
        ("answer", "Resume QA"),
        ("waive-qa", "Waive QA"),
        ("close", "Close"),
        ("hand-off", "Hand off"),
    ]
