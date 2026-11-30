"""The new Mission Control shell's eight addresses, its navigation and Inbox count (#2259)."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_pages import cockpit, mc_shell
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


def _pulse_html(html: str) -> str | None:
    match = re.search(r'<nav class="mc-pulse" id="mc-pulse" aria-label="Pulse">(.*?)</nav>', html, flags=re.S)
    return match and match.group(1)


def _mc_html(snapshot: dict, name: str = "inbox.html") -> str:
    return mc_shell.mc_page(snapshot, next(page for page in mc_shell.MC_PAGES if page.name == name))


def _pulse_text(snapshot: dict) -> str:
    return re.sub(r"<[^>]+>", "", _pulse_html(_mc_html(snapshot)))


def _ticket(template: dict, ticket_id: str, state: str, age: int | None = None, shipped_at: float | None = None) -> dict:
    return dict(template, repo="maxharris1/cleffy", ticket_id=ticket_id, state=state, stuck=state == "stuck",
                wait=None, state_age_seconds=age, shipped_at=shipped_at)


def _with(seeded: dict, tickets: list[tuple], ci: list[tuple[str, int | None]] = (), running: tuple[str, ...] = ()) -> dict:
    snapshot = copy.deepcopy(seeded)
    template = next(row for row in seeded["tickets"] if row["state"] == "building")
    snapshot["tickets"] = [_ticket(template, *shape) for shape in tickets]
    job = next(row for row in seeded["running"] if row["job_state"] == "running")
    snapshot["running"] = [dict(job, repo="maxharris1/cleffy", ticket_id=ticket_id) for ticket_id in running]
    snapshot["queued"] = []
    snapshot["ci_lane"]["cards"] = {
        f"maxharris1/cleffy#ci{n}": {"status": status, "wait": None if wait is None else {"waiting_seconds": wait}}
        for n, (status, wait) in enumerate(ci)
    }
    return snapshot


@pytest.fixture(scope="module")
def busy(seeded: dict) -> dict:
    now = seeded["generated_at_epoch"]
    snapshot = _with(seeded, [
        ("1", "building", 300), ("2", "building", 100), ("3", "review", 50), ("4", "waiting-max"),
        ("5", "stuck", 9000), ("6", "merged", None, now - 3600), ("7", "done", None, now - 2 * 86400),
        ("8", "merged"),
    ], running=("1", "99"))
    snapshot["health"] = {"known": True, "components": [
        {"component": "poller", "state": "up", "configured": True},
        {"component": "relay", "state": "down", "configured": True},
        {"component": "spare", "state": "down", "configured": False},
    ]}
    snapshot["driver_inbox"] = [{"id": 1}, {"id": 2}]
    snapshot["attention"]["driver"] = {"count": 2, "more": 3}
    return snapshot


def test_pulse_values_come_from_the_snapshot(busy: dict) -> None:
    assert mc_shell.pulse_model(busy) == mc_shell.Pulse(
        working=2, waiting=3, shipped=1, slowest=mc_shell.Slowest("Build", 1, 100, False), you=1, driver=5, down=1,
    )
    assert _pulse_text(busy) == (
        "2 working · 3 waiting · 1 shipped in 24h · slowest point: Build · 1 waiting 1m 40s"
        " · you 1 · driver 5 · machine 1 down"
    )
    hrefs = re.findall(r'href="([^"]+)"', _pulse_html(_mc_html(busy)))
    assert hrefs == ["floor.html", "floor.html", "tickets.html", "floor.html", "inbox.html", "inbox.html",
                     "machine.html"]


def test_machine_reads_ok_and_unknown(busy: dict) -> None:
    calm = copy.deepcopy(busy)
    calm["health"]["components"][1]["state"] = "up"
    assert _pulse_text(calm).endswith("machine ok")
    calm["health"] = {"known": False}
    assert _pulse_text(calm).endswith("machine unknown")


def test_slowest_point_picks_the_longest_median_and_ci_uses_its_lane_wait(seeded: dict) -> None:
    board_waits = [("1", "building", 100), ("2", "building", 400), ("3", "building", 1000), ("4", "review", 50)]
    queued = _with(seeded, board_waits, ci=[("queued", 500), ("queued", 900), ("queued", None)])
    assert mc_shell.pulse_model(queued).slowest == mc_shell.Slowest("CI", 2, 500, True)
    assert "slowest point: CI · 2 waiting 8m 20s for a runner · " in _pulse_text(queued)

    running = _with(seeded, board_waits, ci=[("queued", 500), ("running", 900)])
    assert mc_shell.pulse_model(running).slowest == mc_shell.Slowest("CI", 2, 500, False)
    assert "slowest point: CI · 2 waiting 8m 20s · you" in _pulse_text(running)

    tie = _with(seeded, board_waits, ci=[("queued", 400)])
    assert mc_shell.pulse_model(tie).slowest == mc_shell.Slowest("Build", 3, 400, False)
    assert "slowest point: Build · 3 waiting 6m 40s · you" in _pulse_text(tie)

    idle = _with(seeded, [("1", "building"), ("2", "review", 600)], ci=[("queued", None)], running=("2",))
    assert mc_shell.pulse_model(idle).slowest is None
    assert "slowest point" not in _pulse_text(idle)


def test_driver_shows_only_with_driver_inbox(busy: dict) -> None:
    assert "driver 5" in _pulse_text(busy)
    blind = copy.deepcopy(busy)
    del blind["driver_inbox"]
    assert mc_shell.pulse_model(blind).driver is None
    assert "driver" not in _pulse_text(blind)


def test_pulse_is_off_on_floor(seeded: dict) -> None:
    pages = render_pages(seeded)
    assert "mc-pulse" not in pages["floor.html"]
    for name in CURRENT:
        if name != "floor.html":
            assert _pulse_html(pages[name]), name


@pytest.fixture(scope="module")
def edges(seeded: dict) -> dict:
    now = seeded["generated_at_epoch"]
    return _with(seeded, [
        ("1", "building", 600), ("2", "building"),
        ("3", "merged", None, now - 86401), ("4", "merged", None, now - 86400),
        ("5", "merged", None, now), ("6", "merged", None, now + 7200), ("7", "merged", None, now + 1),
    ], ci=[("queued", 30), ("queued", None)])


def test_slowest_point_counts_every_waiting_ticket_and_takes_the_median_of_known_ages(edges: dict) -> None:
    assert mc_shell.pulse_model(edges).slowest == mc_shell.Slowest("Build", 2, 600, False)
    assert "slowest point: Build · 2 waiting 10m 00s · " in _pulse_text(edges)


def test_ci_slowest_point_counts_cards_waiting_with_an_unknown_age(seeded: dict) -> None:
    lane = _with(seeded, [], ci=[("queued", 30)])
    lane["ci_lane"]["cards"]["maxharris1/cleffy#ci1"] = {"status": "queued", "wait": {"waiting_seconds": None}}
    assert mc_shell.pulse_model(lane).slowest == mc_shell.Slowest("CI", 2, 30, True)


def test_shipped_counts_only_the_snapshot_24_hour_window(edges: dict) -> None:
    assert mc_shell.pulse_model(edges).shipped == 2
    assert "· 2 shipped in 24h ·" in _pulse_text(edges)


def test_each_pulse_link_has_its_own_metric(busy: dict) -> None:
    metrics = re.findall(r'data-metric="([^"]+)"', _pulse_html(_mc_html(busy)))
    assert metrics == ["working", "waiting", "shipped", "slowest", "you", "driver", "machine"]


@needs_node
def test_a_poll_keeps_focus_on_the_working_link(tmp_path: Path, seeded: dict) -> None:
    later = copy.deepcopy(seeded)
    later["running"] = seeded["running"][1:]
    later["generated_at_epoch"] += 5
    actions = [["focus", ["href", "floor.html"]], ["focused", "data-metric"], ["poll", later],
               ["focused", "data-metric"]]
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(seeded)["app.js"], seeded, "inbox", ["mc-pulse"],
                      actions)
    assert len(seeded["running"]) > 1
    assert out["text"]["mc-pulse"].startswith(f"{len(later['running'])} working")
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [["a", "working"]] * 2


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "edges"])
def test_the_script_pulse_is_the_server_pulse(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "inbox", ["mc-pulse"], [])
    server = _pulse_html(_mc_html(snapshot))
    assert out["text"]["mc-pulse"] == re.sub(r"<[^>]+>", "", server)
    assert re.findall(r'href="([^"]+)"', out["html"]["mc-pulse"]) == re.findall(r'href="([^"]+)"', server)
    assert re.findall(r'data-metric="([^"]+)"', out["html"]["mc-pulse"]) == re.findall(r'data-metric="([^"]+)"', server)
