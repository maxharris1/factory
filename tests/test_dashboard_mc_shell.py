"""The new Mission Control shell's eight addresses, its navigation and Inbox count (#2259)."""

from __future__ import annotations

import copy
import os
import re
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_page import PAGES, render_page, SCRIPT as APP_SCRIPT
from lib.dashboard_pages import ci, common, floor, inbox, machine, mc_shell, session_drawer, slots, story
from tests.test_dashboard import NOW, make_db
from tests.dashboard_test_support import POLL_HARNESS, _run_page, _snapshot, needs_node, run_harness
from tests.test_dashboard_activity import activity_snapshot
from tests.test_dashboard_machine import account_recovery
from tests.test_dashboard_static import _serve
from tests.test_dashboard_story import RUNNING, _query, _story

CURRENT = {
    "index.html": "Floor", "inbox.html": "Inbox", "backlog.html": "Tickets", "tickets.html": "Tickets",
    "ticket.html": "Tickets", "report.html": "Report", "machine.html": "Machine", "accounts.html": "Machine",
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
    log = root / "orch.log"
    log.write_text("")
    os.utime(log, (NOW - 10, NOW - 10))
    return collect_snapshot(root / "orch.db", log, now=NOW)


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
    assert _nav(html).count('aria-current="page"') == 1
    assert [text for attrs, text in links if 'aria-current="page"' in attrs] == [CURRENT[name]]
    if name in mc_shell.BUILT_SCREENS or name in ("index.html", "inbox.html", "ticket.html", "machine.html",
                                                  "accounts.html"):
        assert "mc-todo" not in html
    else:
        assert '<p class="empty mc-todo">This screen is not built yet.</p>' in html
    assert ('<div id="backlog">' in html) == (name == "backlog.html")
    assert ('id="in-list"' in html) == (name == "inbox.html")
    assert ('<section class="panel" id="mc-fix" aria-label="Needs fixing">' in html) == (name == "machine.html")


@pytest.mark.parametrize("name", list(CURRENT))
def test_each_new_page_is_served_under_the_csp(served, name: str) -> None:
    mod, responses = served
    status, headers, _ = responses[name]
    assert status == 200
    assert headers["content-security-policy"] == mod.SECURITY_HEADERS["Content-Security-Policy"]


def test_index_html_is_the_floor(seeded: dict) -> None:
    assert PAGES == tuple(mc.name for mc in mc_shell.MC_PAGES) and len(PAGES) == 8
    pages = render_pages(seeded)
    floor = pages["index.html"]
    for marker in ('data-page="floor"', 'id="fl-line"', 'id="fl-work"'):
        assert marker in floor, marker
    for classic in ('id="lanes"', 'id="needs-max"'):
        assert classic not in floor, classic
    hrefs = re.findall(r'<a href="([^"]+)"', _nav(floor))
    assert hrefs[:5] == ["index.html", "inbox.html", "tickets.html", "report.html", "machine.html"]
    for name, html in pages.items():
        assert not re.search(r"floor\.html", html), name


def test_inbox_count_is_the_rows_waiting_on_max(three: dict) -> None:
    assert len(inbox.waiting_rows(three)) == 3
    pages = render_pages(three)
    for name in CURRENT:
        badge = _badge(pages[name])
        assert badge.group(1) is None, name
        assert badge.group(2) == "3", name
        assert _inbox_name(pages[name]) == "Inbox, 3 waiting on you", name


def test_inbox_count_is_hidden_at_zero(empty: dict) -> None:
    assert inbox.waiting_rows(empty) == []
    pages = render_pages(empty)
    for name in CURRENT:
        assert _badge(pages[name]).group(1) == " hidden", name
        assert _inbox_name(pages[name]) == "Inbox", name


COUNT_IDS = ["mc-inbox-n", "mc-inbox-say", "mc-tab-inbox-n", "mc-tab-inbox-say", "mc-tab-down-n", "mc-tab-down-say",
             "mc-tab-machine"]


def _script_counts(tmp_path: Path, snapshot: dict, actions: list | None = None) -> dict:
    script = render_static_assets(snapshot)["app.js"]
    return run_harness(tmp_path, POLL_HARNESS, script, snapshot, "inbox", COUNT_IDS, actions or [])


def _script_inbox(tmp_path: Path, snapshot: dict, actions: list | None = None) -> tuple[str, bool, str]:
    out = _script_counts(tmp_path, snapshot, actions)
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


@needs_node
@pytest.mark.parametrize("page", ["machine", "accounts", "inbox", "floor"])
def test_accounts_nav_and_pulse_follow_pair_recovery(tmp_path: Path, seeded: dict, page: str) -> None:
    snapshots = account_recovery(seeded)
    script = render_static_assets(seeded)["app.js"]
    badges = ["mc-machine", "mc-accounts"] if page in ("machine", "accounts") else ["mc-machine"]
    ids = [*COUNT_IDS, *(ident + suffix for ident in badges for suffix in ("-n", "-say"))]
    if page != "floor":
        ids.append("mc-pulse")
    polls = []
    for step, (count, say) in enumerate([(2, ", 2 account/device pairs need attention"),
                                          (1, ", 1 account/device pair needs attention"), (0, "")]):
        snapshot = snapshots[step]
        if step:
            polls.append(["poll", snapshot])
        out = run_harness(tmp_path / str(step), POLL_HARNESS, script, snapshots[0], page, ids, polls)
        for badge in badges:
            assert out["text"][badge + "-n"] == str(count)
            assert out["hidden"][badge + "-n"] is (count == 0)
            assert out["text"][badge + "-say"] == say
        assert out["text"]["mc-tab-down-say"] == ", 1 down"
        assert not out["hidden"]["mc-tab-down-n"]
        html = _mc_html(snapshot, next(mc.name for mc in mc_shell.MC_PAGES if mc.key == page))
        link = re.search(r'<a href="machine.html"[^>]*>(.*?)</a>', _nav(html)).group(1)
        assert link.startswith("Machine")
        hidden = "" if count else " hidden"
        assert f'id="mc-machine-n"{hidden} aria-hidden="true">{count}</span>' in link
        assert f'id="mc-machine-say">{say}</span>' in link
        pulse = _pulse_html(html)
        if page == "floor":
            assert pulse is None
        else:
            assert out["html"]["mc-pulse"] == pulse
            assert ('href="accounts.html"' in pulse) is bool(count)
            if count:
                assert f'accounts <b>{count}</b>' in pulse


def _pulse_text(snapshot: dict) -> str:
    links = re.findall(r"<a [^>]*>(.*?)</a>", _pulse_html(_mc_html(snapshot)))
    return " · ".join(re.sub(r"<[^>]+>", "", link) for link in links)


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
    snapshot["tickets"][3]["wait"] = {"why": "question", "comment_id": None, "detail": None}
    snapshot["tickets"][4]["wait"] = {"why": "stuck", "comment_id": None, "detail": "job-timeout"}
    snapshot["health"] = {"known": True, "components": [
        {"component": "poller", "device": "box", "state": "up", "configured": True},
        {"component": "relay", "device": "box", "state": "down", "configured": True},
        {"component": "spare", "device": "box", "state": "down", "configured": False},
    ]}
    snapshot["driver_inbox"] = [{"id": 1}, {"id": 2}]
    snapshot["attention"]["driver"] = {"count": 2, "more": 3}
    return snapshot


def test_pulse_values_come_from_the_snapshot(busy: dict) -> None:
    assert mc_shell.pulse_model(busy) == mc_shell.Pulse(
        working=2, waiting=3, shipped=1, slowest=mc_shell.Slowest("Build", 1, 100, False), you=2, driver=5, down=1,
    )
    assert _pulse_text(busy) == (
        "2 working · 3 waiting · 1 shipped in 24h · slowest point: Build · 1 waiting 1m 40s"
        " · you 2 · driver 5 · machine 1 down"
    )
    hrefs = re.findall(r'href="([^"]+)"', _pulse_html(_mc_html(busy)))
    assert hrefs == ["index.html", "index.html", "tickets.html", "index.html", "inbox.html", "inbox.html",
                     "machine.html"]


def test_machine_reads_ok_and_unknown(busy: dict) -> None:
    calm = copy.deepcopy(busy)
    calm["health"]["components"][1]["state"] = "up"
    assert _pulse_text(calm).endswith("machine ok")
    calm["health"] = {"known": False}
    assert _pulse_text(calm).endswith("machine unknown")
    calm["health"] = {
        "known": False,
        "components": [{"component": "settings-apply", "device": "box", "state": "down", "configured": True}],
    }
    assert _pulse_text(calm).endswith("machine 1 down")
    calm["health"]["components"][0]["configured"] = False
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
    assert "mc-pulse" not in pages["index.html"]
    for name in CURRENT:
        if name != "index.html":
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
    actions = [["focus", ["href", "index.html"]], ["focused", "data-metric"], ["poll", later],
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
    assert out["html"]["mc-pulse"] == server
    assert out["text"]["mc-pulse"] == re.sub(r"<[^>]+>", "", server)
    assert re.findall(r'href="([^"]+)"', out["html"]["mc-pulse"]) == re.findall(r'href="([^"]+)"', server)
    assert re.findall(r'data-metric="([^"]+)"', out["html"]["mc-pulse"]) == re.findall(r'data-metric="([^"]+)"', server)


@needs_node
@pytest.mark.parametrize(("configured", "expected_down"), [(True, "1"), (False, "0")])
def test_the_script_pulse_matches_server_for_settings_only_unknown_health(
    tmp_path: Path, busy: dict, configured: bool, expected_down: str
) -> None:
    snapshot = copy.deepcopy(busy)
    snapshot["health"] = {
        "known": False,
        "error": None,
        "components": [{
            "component": "settings-apply",
            "device": "box",
            "bot": "",
            "state": "down",
            "configured": configured,
        }],
    }
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "inbox", ["mc-pulse", *COUNT_IDS], [])
    server = _pulse_html(_mc_html(snapshot))
    assert out["html"]["mc-pulse"] == server
    assert out["text"]["mc-tab-down-n"] == expected_down
    assert out["hidden"]["mc-tab-down-n"] is (not configured)


ARTBOARDS = Path(__file__).resolve().parents[1] / "tests/fixtures/dashboard/artboards"
TAB_CURRENT = {
    "index.html": "Floor", "inbox.html": "Inbox", "backlog.html": "Tickets", "tickets.html": "Tickets",
    "ticket.html": "Tickets", "report.html": None, "machine.html": "Machine", "accounts.html": "Machine",
}


def _region(html: str, pattern: str) -> str:
    match = re.search(pattern, html, flags=re.S)
    assert match, pattern
    return match.group(0)


def _tabs_html(html: str) -> str:
    return _region(html, r'<nav class="mc-tabs" aria-label="Screens">.*?</nav>')


def _visible(html: str) -> str:
    parts = [_region(html, r'<header class="topbar".*?</header>'), _region(html, r"<main .*?</main>"), _tabs_html(html)]
    return re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>", "", "".join(parts), flags=re.S))


def _tabs(html: str) -> list[tuple[str, str]]:
    return re.findall(r'<a class="(mc-tab[^"]*)"[^>]*href="([^"]+)"[^>]*>', _tabs_html(html))


def _tab_labels(html: str) -> list[tuple[str, bool]]:
    found = re.findall(r'<a class="mc-tab[^"]*"[^>]*?( aria-current="page")?>([^<]*)', _tabs_html(html))
    return [(label, bool(current)) for current, label in found]


def _pulse_numbers(html: str) -> dict[str, list[int]]:
    pulse = _pulse_html(html) or ""
    return {metric: [int(n) for n in re.findall(r"\d+", re.sub(r"<[^>]+>", "", text))]
            for metric, text in re.findall(r'data-metric="([^"]+)">(.*?)</a>', pulse)}


def _server_counts(html: str) -> dict:
    def count(ident: str) -> tuple[str, bool, str]:
        badge = re.search(rf'<b id="{ident}-n"( hidden)? aria-hidden="true">([^<]*)</b>', html)
        say = re.search(rf'<span class="vh" id="{ident}-say">([^<]*)</span>', html).group(1)
        return badge.group(2), badge.group(1) is not None, say
    machine = re.search(r'<a class="([^"]*)" id="mc-tab-machine"', html).group(1).split()
    return {"inbox": count("mc-tab-inbox"), "down": count("mc-tab-down"), "machine-down": "down" in machine}


@pytest.mark.parametrize("case", ["seeded", "empty", "busy"])
def test_no_artboard_sample_or_placeholder_is_rendered(request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    pulse = mc_shell.pulse_model(snapshot)
    waiting = len(inbox.waiting_rows(snapshot))
    for page in mc_shell.MC_PAGES:
        html = render_page(snapshot, page.name)
        text = _visible(html)
        assert not re.search(r"\[[^\]]*\]", text), (page.name, re.search(r"\[[^\]]*\]", text))
        assert not re.search(r"\bNEW\b", text), page.name
        for sample in ("maxharris1", "75m", "14s ago", "4d for a runner", "11 no runner", "in 75m", "Pause intake",
                       "0 can start", "Claude Max 2", "Gemini Ultra", "Cursor Ultra", "5d 19h", "took 45 of the last 45",
                       "factory#2112", "factory#1587", "12m 26s ago", "n/a"):
            assert not re.search(rf"(?<![0-9A-Za-z]){re.escape(sample)}(?![0-9A-Za-z])", text), (page.name, sample)
        if page.pulse:
            numbers = _pulse_numbers(html)
            assert numbers["working"] == [pulse.working] and numbers["waiting"] == [pulse.waiting], page.name
            assert numbers["shipped"] == [pulse.shipped, 24] and numbers["you"] == [pulse.you], page.name
            assert numbers.get("driver") == (None if pulse.driver is None else [pulse.driver]), page.name
            assert numbers["machine"] == ([pulse.down] if pulse.down else []), page.name
            if pulse.slowest:
                assert numbers["slowest"][0] == pulse.slowest.waiting, page.name
        assert _badge(html).group(2) == str(waiting), page.name
        counts = _server_counts(html)
        assert counts["inbox"][0] == str(waiting) and counts["down"][0] == str(pulse.down or 0), page.name


def test_the_tab_bar_marks_its_page(seeded: dict) -> None:
    for page in mc_shell.MC_PAGES:
        html = mc_shell.mc_page(seeded, page)
        labels = _tab_labels(html)
        assert [label for label, _ in labels] == ["Floor", "Inbox", "Tickets", "Machine"], page.name
        assert [href for _, href in _tabs(html)] == ["index.html", "inbox.html", "tickets.html", "machine.html"]
        current = [label for label, on in labels if on]
        assert current == ([TAB_CURRENT[page.name]] if TAB_CURRENT[page.name] else []), page.name


def test_tab_counts_follow_the_snapshot(empty: dict, busy: dict) -> None:
    for page in mc_shell.MC_PAGES:
        calm = _server_counts(mc_shell.mc_page(empty, page))
        assert calm == {"inbox": ("0", True, ""), "down": ("0", True, ""), "machine-down": False}, page.name
        loud = _server_counts(mc_shell.mc_page(busy, page))
        assert loud == {"inbox": ("2", False, ", 2 waiting on you"), "down": ("1", False, ", 1 down"),
                        "machine-down": True}, page.name


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "busy"])
def test_the_script_tabs_are_the_server_tabs(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    out = _script_counts(tmp_path, snapshot)
    script = {
        ident: (out["text"][f"mc-tab-{ident}-n"], out["hidden"][f"mc-tab-{ident}-n"], out["text"][f"mc-tab-{ident}-say"])
        for ident in ("inbox", "down")
    }
    script["machine-down"] = "down" in out["dump"]["mc-tab-machine"].split()[0].split(".")[1:]
    assert script == _server_counts(_mc_html(snapshot))


def _rule(selector: str) -> str:
    match = re.search(re.escape(selector) + r"\{([^}]*)\}", mc_shell.CSS)
    assert match, selector
    return match.group(1)


ARTBOARD_STYLE = [
    ("TopBar", "gap: 6px 20px; min-height: 48px; padding: 8px {{ pad }}", ".top-row.mc-row",
     "min-height:48px;gap:6px 20px;padding:8px 24px"),
    ("TopBar", "margin-left: auto; display: flex; align-items: center; gap: 10px; min-width: 190px; padding: 5px 10px; "
               "border: 1px solid #414868; background: #0e0e14; color: #8b93b8", ".mc-find",
     "margin-left:auto;display:flex;align-items:center;gap:10px;box-sizing:content-box;min-width:190px;padding:5px 10px;"
     "border:1px solid var(--line-hi);background:var(--field);color:var(--muted)"),
    ("TopBar", "gap: 4px 22px; min-height: 36px; padding: 7px {{ pad }}; background: #1a1b26; "
               "border-bottom: 1px solid #24283b; color: #a9b1d6", ".mc-pulse",
     "gap:4px 22px;min-height:36px;box-sizing:border-box;padding:7px 24px;background:var(--bg);"
     "border-bottom:1px solid var(--line);color:var(--text-2)"),
    ("TopBar", "margin-left: auto; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 16px", ".mc-waits",
     "margin-left:auto;display:flex;flex-wrap:wrap;align-items:center;gap:4px 16px"),
    ("TopBar", "font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase; color: #8b93b8", ".mc-waits-on",
     "font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)"),
    ("TopBar", "repeating-conic-gradient(#f7768e 0 25%, #5a2c3a 0 50%) 0 0 / 4px 4px", ".mc-pulse a.down .mc-blk",
     "repeating-conic-gradient(#f7768e 0 25%,#5a2c3a 0 50%) 0 0/4px 4px"),
    ("FloorPhone", "position: sticky; bottom: 0; display: flex; background: #13141c; border-top: 1px solid #24283b",
     ".mc-tabs", "position:sticky;bottom:0;z-index:3;background:var(--dim);border-top:1px solid var(--line)"),
    ("FloorPhone", ".tab{flex:1 1 0;display:flex;flex-direction:column;align-items:center;justify-content:center;"
                   "min-height:52px;font:500 12px/1.4 'JetBrains Mono',ui-monospace,monospace;color:#a9b1d6}",
     ".mc-tab", "flex:1 1 0;display:flex;flex-direction:column;align-items:center;justify-content:center;"
                "min-height:52px;font:500 12px/1.4 var(--mono);color:var(--text-2)"),
    ("FloorPhone", 'style="color: #9ece6a; box-shadow: inset 0 2px 0 #9ece6a"', ".mc-tab[aria-current=page]",
     "color:var(--ok);box-shadow:inset 0 2px 0 var(--ok)"),
]


def test_current_entry_style_is_the_artboards() -> None:
    from lib.dashboard_pages import common
    base = common.CSS_BASE
    for var, hex_ in (("--line-hi", "#414868"), ("--field", "#0e0e14"), ("--muted", "#8b93b8"), ("--bg", "#1a1b26"),
                      ("--line", "#24283b"), ("--text-2", "#a9b1d6"), ("--dim", "#13141c"), ("--ok", "#9ece6a")):
        assert f"{var}:{hex_}" in base, var
    boards = {name: (ARTBOARDS / f"{name}.dc.html").read_text(encoding="utf-8") for name in ("TopBar", "FloorPhone")}
    assert "pad: compact ? '12px' : '24px'" in boards["TopBar"]
    for board_name, source, selector, css in ARTBOARD_STYLE:
        assert source in boards[board_name], (board_name, source)
        assert css in _rule(selector), selector
    assert '<span aria-hidden="true" style="display: block; width: 8px; height: 14px">' in boards["TopBar"]
    assert _rule(".mc-brand .caret .px") == "height:14px!important"


RETIRED = re.compile(r"\b(?:job|activity|efficiency|evals|health|settings|floor|story)\\?\.html")
LIVE_SCRIPTS = {
    "common.SCRIPT_HEAD": common.SCRIPT_HEAD, "common.SCRIPT_GITHUB": common.SCRIPT_GITHUB,
    "common.SCRIPT_TAIL": common.SCRIPT_TAIL,
    "mc_shell.SCRIPT": mc_shell.SCRIPT, "slots.SCRIPT": slots.SCRIPT, "ci.SCRIPT": ci.SCRIPT,
    "story.SCRIPT_CORE": story.SCRIPT_CORE, "story.SCRIPT": story.SCRIPT, "inbox.SCRIPT": inbox.SCRIPT,
    "machine.SCRIPT": machine.SCRIPT, "session_drawer.SCRIPT": session_drawer.SCRIPT, "floor.SCRIPT": floor.SCRIPT,
}


@needs_node
def test_no_page_links_to_a_retired_address(tmp_path: Path) -> None:
    for name, snapshot in (("layout", _snapshot(tmp_path / "a")), ("activity", activity_snapshot(tmp_path / "b"))):
        pages = render_pages(snapshot)
        for mc in mc_shell.MC_PAGES:
            markup = pages[mc.name]
            out = _run_page(tmp_path / name / mc.key, snapshot, mc.key, re.findall(r'\bid="([^"]+)"', markup))
            for render, text in (("server", markup), ("script", "".join(out["html"].values()))):
                assert not RETIRED.findall(text), (name, mc.name, render, RETIRED.findall(text))
    story_view = _story(tmp_path / "story-ticket", _snapshot(tmp_path / "c"), _query(RUNNING))
    assert f'data-ticket="{RUNNING}"' in story_view
    assert not RETIRED.findall(story_view), RETIRED.findall(story_view)
    found = {}
    for fragment, script in LIVE_SCRIPTS.items():
        assert script in APP_SCRIPT, f"{fragment} is not bundled into app.js"
        if hits := RETIRED.findall(script):
            found[fragment] = hits
    assert not found, found
