"""The Inbox page (#2428): every ticket waiting on Max, once, under the kind of call it waits for."""

from __future__ import annotations

import copy
import html as htmllib
import re
from pathlib import Path

import pytest

from lib.dashboard import render_pages, render_static_assets
from lib.dashboard_pages import inbox, mc_shell
from lib.dashboard_static import read_asset
from lib.max_actions import WHYS
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_layout import _section, _snapshot, needs_node, run_harness

HEADING = {
    "repeat-stop": "Review stopped on a repeat",
    "question": "A question for you",
    "unsat": "A criterion in dispute",
    "stuck": "Stopped, needs a call",
    "capped": "Stopped, needs a call",
    "blocked": "Stopped, needs a call",
    "awaiting-ok": "Waiting for your OK",
    "visual-qa-review": "Waiting for your OK",
    "plan-size": "A plan to approve",
}
STOPS = {"stuck", "capped", "blocked"}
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
def empty(seeded: dict) -> dict:
    return _with_rows(seeded, [])


def _list(html: str) -> str:
    section = _section(html, "in-list")
    return section[section.index(">") + 1:-len("</section>")]


def _groups(html: str) -> list[tuple[str, str, list[str]]]:
    found = re.findall(r'<section class="in-group" aria-label="([^"]*)">.*?<span class="in-n">([^<]*)</span>'
                       r"(.*?)</section>", _list(html), flags=re.S)
    return [(htmllib.unescape(label), count, re.findall(r'data-key="([^"]*)"', rows)) for label, count, rows in found]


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
    assert '<h1 class="vh">Inbox</h1>' in html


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


def test_a_row_reads_its_tone_id_pr_age_and_title(hostile: dict) -> None:
    rows = re.findall(r'<li class="in-row" data-key="[^"]*">(.*?)</li>', _list(render_pages(hostile)["inbox.html"]))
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
@pytest.mark.parametrize("case", ["seeded", "empty", "hostile", "every_why", "github"])
def test_the_script_list_is_the_server_list(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    assert _script(tmp_path, snapshot, ["in-list"])["html"]["in-list"] == _list(render_pages(snapshot)["inbox.html"])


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
    html = render_pages(hostile)["inbox.html"]
    assert "style=" not in _list(html)
    assert "<img" not in html
    assert re.findall(r"<[^>]*\ssrc=([^\s>]*)", html) == ['"/app.js"']
    assert HOSTILE_REPO not in html and HOSTILE_TITLE not in html
    assert f'data-key="{htmllib.escape(HOSTILE_REPO)}#' in html
    assert htmllib.escape(HOSTILE_TITLE) in html
