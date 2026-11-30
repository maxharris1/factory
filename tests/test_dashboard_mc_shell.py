"""The new Mission Control shell's eight addresses, its navigation and Inbox count (#2259)."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_pages import cockpit
from tests.test_dashboard import NOW, make_db
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_layout import _snapshot, needs_node, run_harness
from tests.test_dashboard_static import _serve

CURRENT = {
    "floor.html": "Floor", "inbox.html": "Inbox", "backlog.html": "Tickets", "tickets.html": "Tickets",
    "story.html": "Tickets", "report.html": "Report", "machine.html": "Machine", "accounts.html": "Machine",
}
NAV_TEXTS = ["Floor", "Inbox", "Tickets", "Report", "Machine"]


def _nav(html: str) -> str:
    match = re.search(r'<nav class="mc-nav"[^>]*>(.*?)</nav>', html, flags=re.S)
    assert match, "the page draws the Mission Control nav"
    return match.group(1)


def _links(html: str) -> list[tuple[str, str]]:
    """Each nav link's opening-tag attributes and its own label text."""
    return re.findall(r"<a ([^>]*)>([^<]*)", _nav(html))


def _badge(html: str) -> re.Match:
    match = re.search(r'<span class="mc-n" id="mc-inbox-n"( hidden)?[^>]*>([^<]*)</span>', html)
    assert match, "the Inbox link has its count badge"
    return match


def _inbox_name(html: str) -> str:
    """The Inbox link's accessible name: its text minus the aria-hidden badge."""
    link = re.search(r'<a href="inbox\.html"[^>]*>(.*?)</a>', _nav(html), flags=re.S).group(1)
    link = re.sub(r'<span class="mc-n"[^>]*>[^<]*</span>', "", link)
    return re.sub(r"<[^>]+>", "", link)


def _rows(snapshot: dict, *shapes: tuple[str, str | None]) -> dict:
    snapshot = copy.deepcopy(snapshot)
    template = snapshot["tickets"][0]
    snapshot["tickets"] = [
        dict(template, ticket_id=str(n), state=state,
             wait={"why": why, "comment_id": None, "detail": None} if why else None)
        for n, (state, why) in enumerate(shapes, start=1)
    ]
    return snapshot


WAITING = (("waiting-max", "question"), ("awaiting-ok", "awaiting-ok"), ("merge-queue", "visual-qa-review"),
           ("building", None))


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _snapshot(tmp_path_factory.mktemp("seeded"))


@pytest.fixture(scope="module")
def three(seeded: dict) -> dict:
    return _rows(seeded, *WAITING)


@pytest.fixture(scope="module")
def empty(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("empty")
    make_db(root / "orch.db")
    (root / "orch.log").write_text("")
    return collect_snapshot(root / "orch.db", root / "orch.log", now=NOW)


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory, seeded: dict):
    site = tmp_path_factory.mktemp("site")
    write_snapshot_pages(site, seeded)
    mod, server, thread, request = _serve(site)
    yield mod, {name: request(f"/{name}") for name in CURRENT}
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.mark.parametrize("name", list(CURRENT))
def test_each_address_is_served_with_its_entry_current(served, name: str) -> None:
    _, responses = served
    status, headers, body = responses[name]
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    html = body.decode("utf-8")
    links = _links(html)
    assert [text for _, text in links] == NAV_TEXTS
    assert html.count('aria-current="page"') == 1
    assert [text for attrs, text in links if 'aria-current="page"' in attrs] == [CURRENT[name]]
    assert '<p class="empty">This screen is not built yet.</p>' in html


@pytest.mark.parametrize("name", list(CURRENT))
def test_each_new_page_is_served_under_the_csp(served, name: str) -> None:
    mod, responses = served
    status, headers, _ = responses[name]
    assert status == 200
    assert headers["content-security-policy"] == mod.SECURITY_HEADERS["Content-Security-Policy"]


def test_inbox_count_is_the_rows_waiting_on_max(three: dict) -> None:
    assert len(cockpit.inbox_tickets(three)) == 3
    pages = render_pages(three)
    for name in CURRENT:
        badge = _badge(pages[name])
        assert badge.group(1) is None, name
        assert badge.group(2) == "3", name
        assert _inbox_name(pages[name]) == "Inbox, 3 waiting on you", name


def test_inbox_count_is_hidden_at_zero(empty: dict) -> None:
    assert cockpit.inbox_tickets(empty) == []
    pages = render_pages(empty)
    for name in CURRENT:
        assert _badge(pages[name]).group(1) == " hidden", name
        assert _inbox_name(pages[name]) == "Inbox", name


def _script_inbox(tmp_path: Path, snapshot: dict, actions: list | None = None) -> tuple[str, bool, str]:
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "inbox", ["mc-inbox-n", "mc-inbox-say"], actions or [])
    return out["text"]["mc-inbox-n"], out["hidden"]["mc-inbox-n"], out["text"]["mc-inbox-say"]


def _server_inbox(snapshot: dict) -> tuple[str, bool, str]:
    html = render_pages(snapshot)["inbox.html"]
    badge = _badge(html)
    say = re.search(r'<span class="vh" id="mc-inbox-say">([^<]*)</span>', html).group(1)
    return badge.group(2), badge.group(1) is not None, say


@needs_node
@pytest.mark.parametrize("case", ["seeded", "three", "empty"])
def test_the_script_inbox_count_is_the_server_count(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    assert _script_inbox(tmp_path, snapshot) == _server_inbox(snapshot)


@needs_node
def test_a_poll_that_drops_a_waiting_ticket_lowers_the_count(tmp_path: Path, three: dict) -> None:
    fewer = _rows(three, *WAITING[1:])
    fewer["generated_at_epoch"] += 2
    assert _script_inbox(tmp_path / "before", three) == ("3", False, ", 3 waiting on you")
    assert _script_inbox(tmp_path / "after", three, [["poll", fewer]]) == ("2", False, ", 2 waiting on you")
