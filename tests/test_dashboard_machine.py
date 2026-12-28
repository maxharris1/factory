"""The Machine page frame and its Needs fixing panel (#2458)."""

from __future__ import annotations

import copy
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from lib import dashboard, heal, health, orch_settings, orch_yml, settings_apply
from lib.dashboard import collect_snapshot, render_pages, render_static_assets
from lib.dashboard_pages import machine, mc_shell
from tests.pool_helpers import TARGET_MACHINES_YML
from tests.test_dashboard import NOW, make_db
from tests.dashboard_test_support import (
    PENDING, POLL_HARNESS, _no_script, _snapshot, needs_node, run_harness, settings_run,
    settings_snapshot,
)
from tests.test_device_requests import Restarts


def _row(component: str, state: str, device: str = "mac", **extra) -> dict:
    age = extra.get("last_seen_age_seconds")
    return {"component": component, "device": device, "bot": "claude-bot", "state": state, "configured": True,
            "reason": None, "last_seen_age_seconds": None, "last_seen_et": None if age is None else "09:00",
            "interval_seconds": 15.0, "pid": 10, "started_at": None, "started_at_et": None, "version": "unknown",
            "stale_code": False, "label": f"{component} @ {device}", "anchor": f"health-{component}-{device}",
            **extra}


UP = [_row("poller", "up", last_seen_age_seconds=5)]
DOWN = [
    _row("waiter", "down", reason="no heartbeat for 12m", last_seen_age_seconds=720),
    _row("relay", "down", device="mini"),
    _row("spare", "down", configured=False, reason="retired"),
    _row("poller", "stale", reason="no heartbeat for 2m", last_seen_age_seconds=120),
    _row("dashboard", "up", last_seen_age_seconds=5),
]


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _snapshot(tmp_path_factory.mktemp("machine"))


def _with_health(base: dict, health: dict) -> dict:
    snapshot = copy.deepcopy(base)
    snapshot["health"] = {**snapshot["health"], **health}
    return snapshot


CASES = {
    "healthy": {"known": True, "error": None, "components": UP},
    "down": {"known": True, "error": None, "components": DOWN},
    "unknown": {"known": False, "error": "status.db unreadable", "components": []},
    "unknown-settings-down": {
        "known": False,
        "error": None,
        "components": [
            _row("settings-apply", "down", device="box", bot="", pid=None,
                 reason="2 failed passes in a row: spool unreadable"),
        ],
    },
    "unknown-settings-unconfigured": {
        "known": False,
        "error": None,
        "components": [
            _row("settings-apply", "down", device="box", bot="", pid=None, configured=False,
                 reason="2 failed passes in a row: spool unreadable"),
        ],
    },
}


def _device(name: str, probe: dict | None, slot_max: int | None = 2, enabled: bool = True) -> dict:
    return {"name": name, "slot_max": slot_max, "held": 0, "enabled": enabled, "drain": False, "local": False,
            "placeholder": False, "harnesses": [], "probe": probe, "local_overrides": []}


def _failed_probe(now: float, error: str | None = "exited 124: timed out", answered_ago: float | None = 7200) -> dict:
    return {"tried_at": now - 40, "tried_age_seconds": 40, "answered": False,
            "answered_at": None if answered_ago is None else now - answered_ago, "error": error}


def _probe_row(device: str, state: str, **extra) -> dict:
    return _row("device-probe", state, device=device, bot=None, interval_seconds=60.0, **extra)


def _with_devices(base: dict, devices: list[dict], components: list[dict]) -> dict:
    snapshot = _with_health(base, {"known": True, "error": None, "components": components})
    snapshot["slots"] = {**snapshot["slots"], "devices": devices}
    return snapshot


def _unreachable(base: dict) -> dict:
    now = base["generated_at_epoch"]
    return _with_devices(
        base,
        [_device("box", _failed_probe(now)), _device("mac", {"tried_at": now - 5, "tried_age_seconds": 5,
                                                             "answered": True, "answered_at": now - 5,
                                                             "error": None})],
        [_probe_row("box", "down", reason="exited 124: timed out"), _probe_row("mac", "up"),
         _row("waiter", "down", reason="no heartbeat for 12m", last_seen_age_seconds=720)],
    )


def _faults(inner: str) -> list[list[str]]:
    return [re.findall(r">([^<]+)<", fault)
            for fault in re.findall(r'<div class="mc-m-fault">(.*?)</div>', _body(inner), flags=re.S)]


def _fix(html: str) -> str:
    match = re.search(r'<section class="panel" id="mc-fix" aria-label="Needs fixing">(.*?)</section>', html,
                      flags=re.S)
    assert match, "machine.html draws the Needs fixing panel"
    return match.group(1)


def _page_fix(snapshot: dict) -> str:
    return _fix(render_pages(snapshot)["machine.html"])


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.top: list[str] = []
        self.classes: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if self.depth == 0:
            self.top.append(tag)
        self.classes += (dict(attrs).get("class") or "").split()
        self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        self.depth -= 1


def _tree(inner: str) -> _Tree:
    tree = _Tree()
    tree.feed(inner)
    return tree


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


def _body(inner: str) -> str:
    return re.sub(r"^<h2>.*?</h2>", "", inner, flags=re.S)


def test_nothing_wrong_is_one_line(base: dict) -> None:
    inner = _page_fix(_with_health(base, CASES["healthy"]))
    tree = _tree(inner)
    assert tree.top == ["h2", "p"]
    assert _text(_body(inner)) == "Nothing needs fixing."
    assert _text(re.match(r"<h2>.*?</h2>", inner).group(0)) == "Needs fixing"
    assert "bad" not in tree.classes


@pytest.mark.parametrize(("error", "line"), [
    ("status.db unreadable", "Health is unknown: status.db unreadable."),
    (None, "Health is unknown."),
])
def test_unknown_health_is_not_nothing_wrong(base: dict, error: str | None, line: str) -> None:
    inner = _page_fix(_with_health(base, {"known": False, "error": error, "components": UP}))
    assert _tree(inner).top == ["h2", "p"]
    assert _text(_body(inner)) == line
    assert "Nothing needs fixing." not in inner


def test_unknown_health_with_settings_down_shows_fault_and_unknown_note(base: dict) -> None:
    inner = _page_fix(_with_health(base, CASES["unknown-settings-down"]))
    assert _tree(inner).top == ["h2", "div", "p"]
    assert '<span class="count bad">1</span>' in inner
    assert _faults(inner) == [["1 service down", "settings-apply on box", "2 failed passes in a row: spool unreadable"]]
    assert '<p class="empty">Health is unknown.</p>' in inner

    unconfigured = _page_fix(_with_health(base, CASES["unknown-settings-unconfigured"]))
    assert _tree(unconfigured).top == ["h2", "p"]
    assert "count bad" not in unconfigured
    assert _text(_body(unconfigured)) == "Health is unknown."


def test_down_components_are_listed_with_their_reasons(base: dict) -> None:
    inner = _page_fix(_with_health(base, CASES["down"]))
    heading = re.match(r"<h2>(.*?)</h2>", inner).group(1)
    assert _text(heading) == "Needs fixing2"
    assert re.search(r'<span class="count bad">2</span>', heading)
    body = _body(inner)
    assert "2 services down" in _text(body)
    facts = re.findall(r"<li>(.*?)</li>", body, flags=re.S)
    assert [re.findall(r">([^<]+)<", fact) for fact in facts] == [
        ["waiter · claude-bot on mac", "no heartbeat for 12m"],
        ["relay · claude-bot on mini", "never seen"],
    ]
    assert "spare" not in inner and "poller" not in inner and "retired" not in inner


def test_one_down_component_reads_singular(base: dict) -> None:
    inner = _page_fix(_with_health(base, {"known": True, "components": DOWN[:1]}))
    assert "1 service down" in _text(inner)
    assert "1 services" not in _text(inner)


@pytest.mark.parametrize("case", list(CASES))
def test_the_count_matches_the_pulse(base: dict, case: str) -> None:
    snapshot = _with_health(base, CASES[case])
    heading = re.match(r"<h2>(.*?)</h2>", _page_fix(snapshot)).group(1)
    count = re.search(r'<span class="count bad">(\d+)</span>', heading)
    assert (int(count.group(1)) if count else 0) == (mc_shell.pulse_model(snapshot).down or 0)


def test_an_unreachable_device_heads_the_list(base: dict) -> None:
    inner = _page_fix(_unreachable(base))
    assert re.search(r'<span class="count bad">2</span>', re.match(r"<h2>(.*?)</h2>", inner).group(1))
    assert _faults(inner) == [
        ["box is offline", "2 slots unavailable",
         "Last checked 40s ago", "checks every 1m 00s",
         "Error", "exited 124: timed out",
         "Last online", "2h 00m ago",
         "Turn off box"],
        ["1 service down", "waiter · claude-bot on mac", "no heartbeat for 12m"],
    ]
    assert '<p class="mc-m-chips"><span class="chip bad">2 slots unavailable</span></p>' in inner
    assert ('<button class="mc-m-btn mc-m-warn" type="button" data-device="box" data-field="enabled" disabled="">'
            'Turn off box</button>') in inner


def test_an_unprobed_device_is_not_out_of_reach(base: dict) -> None:
    inner = _page_fix(_with_devices(base, [_device("box", None)], UP))
    assert _text(_body(inner)) == "Nothing needs fixing."


def test_a_down_component_on_an_unreachable_device_is_counted_once(base: dict) -> None:
    now = base["generated_at_epoch"]
    snapshot = _with_devices(base, [_device("box", _failed_probe(now), slot_max=1)], [
        _probe_row("box", "down", reason="exited 124: timed out"),
        _row("waiter", "down", device="box", reason="no heartbeat for 12m", last_seen_age_seconds=720),
        _row("relay", "down", device="box"),
    ])
    inner = _page_fix(snapshot)
    assert re.search(r'<span class="count bad">1</span>', re.match(r"<h2>(.*?)</h2>", inner).group(1))
    assert [fault[:3] for fault in _faults(inner)] == [["box is offline", "2 services down",
                                                        "1 slot unavailable"]]
    assert "waiter" not in inner and "relay" not in inner


def test_a_device_that_never_answered_says_so(base: dict) -> None:
    now = base["generated_at_epoch"]
    snapshot = _with_devices(base, [_device("box", _failed_probe(now, error=None, answered_ago=None),
                                            enabled=False)], [])
    assert _faults(_page_fix(snapshot)) == [[
        "box is offline",
        "Last checked 40s ago", "interval unknown",
        "Error", "no answer recorded",
        "Last online", "never",
    ]]
    assert "mc-m-chips" not in _page_fix(snapshot)


def _old_code(base: dict) -> dict:
    now = base["generated_at_epoch"]
    stale = {"stale_code": True, "version": "old1111"}
    return _with_health(base, {"known": True, "error": None, "code_version": "abc1234", "components": [
        _row("waiter", "up", **stale, heal={"decision": "skip", "code": "backoff",
                                            "reason": "3 restarts in 30m, backing off", "until": now + 1800,
                                            "decided_age_seconds": 10}),
        _row("listener", "up", device="box", **stale,
             heal={"decision": "drain", "code": "draining",
                   "reason": "stale code, waiting for the waiter to stop claiming", "until": None,
                   "decided_age_seconds": 10}),
        _row("relay", "up", device="box", **stale,
             heal={"decision": "unknown", "reason": "no self-heal pass on box owns orch-relay"}),
        _row("dashboard", "up", bot=None, **stale),
        _row("poller", "up", last_seen_age_seconds=5),
        _row("spare", "up", configured=False, **stale),
    ]})


def test_old_code_shows_each_self_heal_reason_or_unknown(base: dict) -> None:
    inner = _page_fix(_old_code(base))
    assert re.search(r'<span class="count bad">4</span>', re.match(r"<h2>(.*?)</h2>", inner).group(1))
    assert _faults(inner) == [[
        "4 services on older software",
        "Latest version", "abc1234",
        "waiter · claude-bot on mac runs old1111", "3 restarts in 30m, backing off, next try in 30m 00s",
        "listener · claude-bot on box runs old1111", "stale code, waiting for the waiter to stop claiming",
        "relay · claude-bot on box runs old1111", "unknown: no self-heal pass on box owns orch-relay",
        "dashboard on mac runs old1111", "unknown",
    ]]
    assert "spare" not in inner and "poller" not in inner


def _old_code_out_of_service(base: dict) -> dict:
    now = base["generated_at_epoch"]
    stale = {"stale_code": True, "version": "old1111"}
    snapshot = _with_devices(base, [_device("box", _failed_probe(now), slot_max=1)], [
        _probe_row("box", "down", reason="exited 124: timed out"),
        _row("waiter", "down", device="box", reason="device exited 124: timed out", **stale),
        _row("relay", "up", device="box", **stale),
        _row("poller", "down", reason="no heartbeat for 10m", last_seen_age_seconds=600, **stale),
        _row("dashboard", "up", bot=None, **stale),
    ])
    snapshot["health"]["code_version"] = "abc1234"
    return snapshot


def test_a_down_or_unreachable_component_is_not_on_old_code(base: dict) -> None:
    inner = _page_fix(_old_code_out_of_service(base))
    assert re.search(r'<span class="count bad">3</span>', re.match(r"<h2>(.*?)</h2>", inner).group(1))
    assert [fault[0] for fault in _faults(inner)] == [
        "box is offline", "1 service down", "1 service on older software"]
    assert _faults(inner)[2] == ["1 service on older software", "Latest version", "abc1234",
                                 "dashboard on mac runs old1111", "unknown"]


def _ci_pool(base: dict, queued: int, error: str | None) -> dict:
    snapshot = _with_health(base, CASES["healthy"])
    now = snapshot["generated_at_epoch"]
    snapshot["ci_pool"] = {**snapshot["ci_pool"], "reads": [
        {"repo": "acme/ok", "read_at": now - 10, "age_seconds": 10, "ok": True, "error": None},
        {"repo": "acme/web", "read_at": now - 90, "age_seconds": 90, "ok": False, "error": error},
    ]}
    snapshot["ci_lane"]["queued"] = queued
    return snapshot


@pytest.mark.parametrize(("queued", "error", "fault"), [
    (2, "HTTP 502",
     ["CI runner pool: 1 read failing", "2 PRs waiting on a runner", "acme/web", "HTTP 502, 1m 30s ago"]),
    (0, None, ["CI runner pool: 1 read failing", "acme/web", "no error recorded, 1m 30s ago"]),
])
def test_ci_pool_fault_shows_the_error_and_age(base: dict, queued: int, error: str | None, fault: list) -> None:
    inner = _page_fix(_ci_pool(base, queued, error))
    assert _faults(inner) == [fault]
    assert re.search(r'<span class="count bad">1</span>', re.match(r"<h2>(.*?)</h2>", inner).group(1))


def _every_fault(base: dict) -> dict:
    snapshot = _ci_pool(base, 1, "HTTP 502")
    snapshot["health"] = _old_code(base)["health"]
    snapshot["health"]["components"] = [*DOWN[:1], *snapshot["health"]["components"][:1]]
    return snapshot


def test_faults_run_down_then_old_code_then_ci_pool(base: dict) -> None:
    assert [fault[0] for fault in _faults(_page_fix(_every_fault(base)))] == [
        "1 service down", "1 service on older software", "CI runner pool: 1 read failing"]


def test_machine_frame_has_its_heading_and_sub_nav(base: dict) -> None:
    html = render_pages(base)["machine.html"]
    assert '<h1 class="mc-m-title">Machine</h1>' in html
    nav = re.search(r'<nav class="mc-m-sub" aria-label="Machine">(.*?)</nav>', html, flags=re.S).group(1)
    assert re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)', nav) == [
        ("machine.html", ' aria-current="page"', "Health and devices"),
        ("accounts.html", "", "Accounts"),
        ("accounts.html#routing", "", "Routing"),
        ("accounts.html#rules", "", "Rules"),
    ]
    assert "This screen is not built yet." not in html


def account_recovery(base: dict) -> list[dict]:
    snapshots = []
    for step in range(3):
        snapshot = _with_health(base, {"known": True, "components": DOWN[:1]})
        snapshot["generated_at_epoch"] += step
        mac = {"device": "mac", "status": "signed-out" if step == 0 else "ok"}
        snapshot["accounts"] = [{"id": "claude-b", "signed_in_on": [
            mac, {"device": "mini", "status": "ok", "held": step < 2}, mac, {"device": "box", "status": "ok"},
        ]}]
        snapshots.append(snapshot)
    return snapshots


def test_accounts_subnav_badge_on_both_machine_pages(base: dict) -> None:
    expected = [(2, ", 2 account/device pairs need attention"), (1, ", 1 account/device pair needs attention"), (0, "")]
    for snapshot, (count, say) in zip(account_recovery(base), expected):
        for page in ("machine.html", "accounts.html"):
            html = dashboard.render_page(snapshot, page)
            nav = re.search(r'<nav class="mc-m-sub"[^>]*>(.*?)</nav>', html).group(1)
            link = re.search(r'<a href="accounts.html"[^>]*>(.*?)</a>', nav).group(1)
            assert link.startswith("Accounts")
            hidden = "" if count else " hidden"
            assert f'id="mc-accounts-n"{hidden} aria-hidden="true">{count}</span>' in link
            assert f'id="mc-accounts-say">{say}</span>' in link


def _script_fix(tmp_path: Path, snapshot: dict, actions: list | None = None) -> str:
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                      ["mc-fix"], actions or [])
    return out["html"]["mc-fix"]


@needs_node
@pytest.mark.parametrize("case", [*CASES, "unreachable"])
def test_the_script_needs_fixing_is_the_server_needs_fixing(tmp_path: Path, base: dict, case: str) -> None:
    snapshot = _unreachable(base) if case == "unreachable" else _with_health(base, CASES[case])
    server = _page_fix(snapshot)
    poll = copy.deepcopy(snapshot)
    poll["generated_at_epoch"] += 2
    assert _script_fix(tmp_path, snapshot, [["poll", poll]]) == server


@needs_node
@pytest.mark.parametrize("case", ["old-code", "out-of-service", "ci-pool", "every"])
def test_the_script_draws_old_code_and_ci_pool_as_the_server_does(tmp_path: Path, base: dict, case: str) -> None:
    build = {"old-code": _old_code, "out-of-service": _old_code_out_of_service,
             "ci-pool": lambda b: _ci_pool(b, 2, "HTTP 502"), "every": _every_fault}[case]
    snapshot = build(base)
    assert _script_fix(tmp_path, snapshot) == _page_fix(snapshot)


@needs_node
def test_the_panel_clears_on_the_next_poll(tmp_path: Path, base: dict) -> None:
    down = _with_health(base, CASES["down"])
    healthy = _with_health(base, CASES["healthy"])
    healthy["generated_at_epoch"] += 2
    assert "2 services down" in _text(_script_fix(tmp_path / "before", down))
    inner = _script_fix(tmp_path / "after", down, [["poll", healthy]])
    assert _tree(inner).top == ["h2", "p"]
    assert _text(_body(inner)) == "Nothing needs fixing."
    assert "bad" not in _tree(inner).classes


@needs_node
def test_an_unreachable_device_clears_on_the_next_poll(tmp_path: Path, base: dict) -> None:
    out = _unreachable(base)
    back = copy.deepcopy(out)
    back["slots"]["devices"][0]["probe"] = {**out["slots"]["devices"][1]["probe"]}
    back["health"]["components"] = UP
    back["generated_at_epoch"] += 2
    assert "box is offline" in _text(_script_fix(tmp_path / "before", out))
    inner = _script_fix(tmp_path / "after", out, [["poll", back]])
    assert _text(_body(inner)) == "Nothing needs fixing."


def _collected(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(TARGET_MACHINES_YML.replace("    enabled: false\n", ""), encoding="utf-8")
    store = health.HealthStore(db, devices={"pc", "box", "mac"}, clock=lambda: NOW - 40, uptime=lambda: None)
    store.beat(health.DEVICE_PROBE, "pc", pid=7, interval=60)
    store.checked(health.DEVICE_PROBE, "mac", pid=7, interval=60)
    return collect_snapshot(db, tmp_path / "unused.log", now=NOW, machines_path=machines)


def _failed_probe_first(inner: str) -> None:
    assert _faults(inner)[0][0] == "mac is offline"
    assert "box is offline" not in inner
    assert "device-probe on box" in inner
    assert "Last checked 40s ago" in inner and "checks every 1m 00s" in inner
    assert "— ago" not in inner


def test_a_failed_probe_heads_the_list_and_a_device_never_tried_does_not(tmp_path: Path) -> None:
    _failed_probe_first(_page_fix(_collected(tmp_path)))


@needs_node
def test_the_script_puts_a_failed_probe_ahead_of_a_device_never_tried(tmp_path: Path) -> None:
    _failed_probe_first(_script_fix(tmp_path / "js", _collected(tmp_path)))


EXTERNAL = [r"https?:", r"(?<![:\w])//[A-Za-z0-9.-]+\.[A-Za-z]", r"data:", r"@import", r"<style", r"\son\w+=",
            r"innerHTML"]


def test_machine_loads_no_external_asset(base: dict) -> None:
    snapshot = _with_health(base, CASES["down"])
    for name, text in (("machine.html", render_pages(snapshot)["machine.html"]), ("CSS", machine.CSS),
                       ("SCRIPT", machine.SCRIPT)):
        for pattern in EXTERNAL:
            assert not re.search(pattern, text), (name, pattern)


def _top_level_rules(css: str) -> list[tuple[str, str]]:
    rules, at = [], 0
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    while (open_at := css.find("{", at)) != -1:
        prelude = css[at:open_at].strip()
        depth, end = 1, open_at + 1
        while depth:
            depth += {"{": 1, "}": -1}.get(css[end], 0)
            end += 1
        if not prelude.startswith("@"):
            rules.append((prelude, css[open_at + 1:end - 1]))
        at = end
    return rules


def _matches(selector: str, tag: str, ident: str | None, classes: set[str]) -> tuple[int, int, int] | None:
    *ancestors, last = selector.split()
    if any(part not in ("#hud", "main", "main#hud") for part in ancestors):
        return None
    parts = re.fullmatch(r"([a-z][a-z0-9]*)?((?:[#.][\w-]+)*)", last)
    if not parts:
        return None
    ids = re.findall(r"#([\w-]+)", parts.group(2))
    cls = re.findall(r"\.([\w-]+)", parts.group(2))
    if parts.group(1) not in (None, tag) or any(i != ident for i in ids) or not set(cls) <= classes:
        return None
    return (len(ids) + ancestors.count("#hud") + ancestors.count("main#hud"), len(cls),
            bool(parts.group(1)) + ancestors.count("main") + ancestors.count("main#hud"))


def _grid_column(css: str, tag: str, ident: str | None, classes: set[str]) -> str | None:
    best: tuple | None = None
    for order, (selectors, body) in enumerate(_top_level_rules(css)):
        value = re.search(r"(?:^|;)\s*grid-column\s*:\s*([^;]+)", body)
        for selector in selectors.split(","):
            spec = value and _matches(selector.strip(), tag, ident, classes)
            if spec and (best is None or (spec, order) >= best[:2]):
                best = (spec, order, value.group(1).strip().replace(" ", ""))
    return best[2] if best else None


class _HudChildren(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.depth: int | None = None
        self.children: list[tuple[str, str | None, set[str]]] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attrs = dict(attrs)
        if self.depth is None:
            if tag == "main" and attrs.get("id") == "hud":
                self.depth = 0
            return
        if self.depth == 0:
            self.children.append((tag, attrs.get("id"), set((attrs.get("class") or "").split())))
        if tag not in ("br", "img", "input", "meta", "link", "hr", "wbr"):
            self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self.depth is None:
            return
        if self.depth == 0:
            self.depth = None
            return
        self.depth -= 1


@pytest.mark.parametrize("case", list(CASES))
def test_every_machine_page_row_spans_the_full_grid(base: dict, case: str) -> None:
    snapshot = _with_health(base, CASES[case])
    parser = _HudChildren()
    parser.feed(_no_script(render_pages(snapshot)["machine.html"]))
    css = render_static_assets(snapshot)["app.css"]
    assert [tag for tag, _, _ in parser.children] == ["div", "section", "section", "section", "details"]
    for tag, ident, classes in parser.children:
        assert _grid_column(css, tag, ident, classes) == "1/-1", (tag, ident, sorted(classes))


def _devices_html(html: str) -> str:
    match = re.search(r'<section class="panel" id="mc-devices" aria-label="Devices">(.*?)</section>', html,
                      flags=re.S)
    assert match, "machine.html draws the Devices panel"
    return match.group(1)


def _page_devices(snapshot: dict) -> str:
    return _devices_html(render_pages(snapshot)["machine.html"])


def _card(markup: str, device: str) -> str:
    pattern = rf'<article class="mc-m-card[^"]*" data-device="{re.escape(device)}">.*?</article>'
    match = re.search(pattern, markup, flags=re.S)
    assert match, f"missing device card for {device}"
    return match.group(0)


def _ctl(card_html: str) -> str:
    match = re.search(r'<div class="mc-m-ctl">.*?</article>', card_html, flags=re.S)
    assert match, "missing controls block in device card"
    return match.group(0)


def _machine_harness(session: dict | None = None, reply: dict | list[dict] | None = None) -> str:
    preamble = ""
    stubs = ""
    if session is not None:
        stubs += ("  if (url === '/api/session') return Promise.resolve({ok: true, status: 200, json: () =>\n"
                  f"    Promise.resolve({json.dumps(session)})}});\n"
                  "  if (url === '/api/signout') return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({})});\n")
    if reply is not None:
        replies = reply if isinstance(reply, list) else [reply]
        preamble += f"const settingsReplies = {json.dumps(replies)};\nlet settingsReplyAt = 0;\nconst heldSettings = [];\n"
        stubs += ("  if (url === '/api/settings') { steps.push({post: url, method: opts.method, body: JSON.parse(opts.body),\n"
                  "    csrf: opts.headers['X-Factory-CSRF']});\n"
                  "    const r = settingsReplies[Math.min(settingsReplyAt++, settingsReplies.length - 1)];\n"
                  "    if (r.network) return Promise.reject(new Error('network'));\n"
                  "    const response = {ok: r.status < 300, status: r.status, json: () => Promise.resolve(r.body)};\n"
                  "    return r.defer ? new Promise(resolve => heldSettings.push(() => resolve(response)))\n"
                  "      : Promise.resolve(response); }\n")
    fetch_decl = "global.fetch = (url, opts) => {"
    marker = "  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);"
    extra_actions = (
        "    } else if (kind === 'type') {\n"
        "      const card = find(ids['mc-devices'], n => n.tagName === 'article' && n.attrs['data-device'] === arg.device);\n"
        "      if (!card) throw new Error('missing card: ' + arg.device);\n"
        "      const input = find(card, n => n.tagName === 'input' && n.attrs['data-field'] === 'slot_max');\n"
        "      if (!input) throw new Error('missing slot_max input: ' + arg.device);\n"
        "      input.value = String(arg.value);\n"
        "      fire(input, 'input');\n"
        "    } else if (kind === 'type_orch') {\n"
        "      const row = find(ids['mc-orch'], n => n.attrs['data-orch'] === arg.field);\n"
        "      find(row, n => n.tagName === 'input').value = arg.value;\n"
        "    } else if (kind === 'choose') {\n"
        "      const card = find(ids['mc-devices'], n => n.tagName === 'article' && n.attrs['data-device'] === arg.device);\n"
        "      const pick = card && find(card, n => n.tagName === 'select' && n.attrs['data-field'] === 'component');\n"
        "      if (!pick) throw new Error('missing component select: ' + arg.device);\n"
        "      pick.value = String(arg.value);\n"
        "      fire(pick, 'change');\n"
        "    } else if (kind === 'click_in') {\n"
        "      const root = ids[arg.panel || 'mc-devices'];\n"
        "      let scope = root;\n"
        "      if ((arg.panel || 'mc-devices') === 'mc-devices' && arg.device) {\n"
        "        scope = find(root, n => n.tagName === 'article' && n.attrs['data-device'] === arg.device);\n"
        "      }\n"
        "      if (!scope) throw new Error('missing scope: ' + JSON.stringify(arg));\n"
        "      const node = find(scope, n => n.tagName === 'button' && n.attrs['data-field'] === arg.field &&\n"
        "        (arg.panel !== 'mc-fix' || n.attrs['data-device'] === (arg.device == null ? '' : arg.device)) &&\n"
        "        (arg.fault === undefined || n.attrs['data-fault'] === arg.fault));\n"
        "      if (!node) throw new Error('missing button: ' + JSON.stringify(arg));\n"
        "      steps.push({clicked: arg, disabled: !!node.disabled, disabled_attr: node.hasAttribute('disabled')});\n"
        "      fire(node, 'click');\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 0));\n"
        "    } else if (kind === 'open_off') {\n"
        "      const off = find(ids['mc-devices'], n => n.className.split(' ').includes('mc-m-off'));\n"
        "      off.open = true;\n"
        "      fire(off, 'toggle');\n"
        "    } else if (kind === 'settle_settings') {\n"
        "      heldSettings.splice(0).forEach(resolve => resolve());\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 0));\n"
        "    } else if (kind === 'sign_out') {\n"
        "      const node = find(ids['mc-devices'], n => n.tagName === 'button' && n.textContent === 'Sign out');\n"
        "      if (!node) throw new Error('missing Sign out button');\n"
        "      fire(node, 'click');\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 0));\n"
        "    } else if (kind === 'read') {\n"
        "      const slotVal = (dev) => {\n"
        "        const card = ids['mc-devices'] && find(ids['mc-devices'], n => n.tagName === 'article' && n.attrs['data-device'] === dev);\n"
        "        const inp = card && find(card, n => n.tagName === 'input' && n.attrs['data-field'] === 'slot_max');\n"
        "        return inp ? {value: inp.value, disabled: !!inp.disabled, disabled_attr: inp.hasAttribute('disabled')} : null;\n"
        "      };\n"
        "      const ctlState = (dev) => {\n"
        "        const card = ids['mc-devices'] && find(ids['mc-devices'], n => n.tagName === 'article' && n.attrs['data-device'] === dev);\n"
        "        const state = (n) => n ? {value: n.value, disabled: !!n.disabled, disabled_attr: n.hasAttribute('disabled')} : null;\n"
        "        return card ? Object.fromEntries(['component', 'restart', 'update-code'].map(f =>\n"
        "          [f, state(find(card, n => n.attrs['data-field'] === f))])) : null;\n"
        "      };\n"
        "      steps.push({read: arg,\n"
        "        ctl: Object.fromEntries((status.slots.devices || []).map(d => [d.name, ctlState(d.name)])),\n"
        "        fix_html: ids['mc-fix'] ? ids['mc-fix'].children.map(c => c.html()).join('') : null,\n"
        "        dev_html: ids['mc-devices'] ? ids['mc-devices'].children.map(c => c.html()).join('') : null,\n"
        "        slots: Object.fromEntries((status.slots.devices || []).map(d => [d.name, slotVal(d.name)]))});\n"
        "    } else if (kind === 'press') {"
    )
    harness = (
        POLL_HARNESS.replace(fetch_decl, preamble + fetch_decl, 1)
        .replace(marker, stubs + marker)
        .replace("    } else if (kind === 'press') {", extra_actions)
    )
    assert marker in harness and "kind === 'click_in'" in harness
    return harness


def _run_machine(
    tmp_path: Path, snapshot: dict, *, session: dict | None = None, reply: dict | list[dict] | None = None,
    actions: list | None = None, ids: list[str] | None = None,
) -> dict:
    return settings_run(tmp_path, snapshot, _machine_harness(session, reply), actions, ids)


SIGNED_IN = {"signed_in": True, "login": "maxharris1", "csrf": "csrf-value"}


def _rich_snapshot(base: dict) -> dict:
    now = base["generated_at_epoch"]
    ok_probe = {"tried_at": now - 5, "tried_age_seconds": 5, "answered": True, "answered_at": now - 5, "error": None}
    devices = [
        {**_device("pc", ok_probe, slot_max=3, enabled=True), "local": True, "held": 2, "drain": True},
        {**_device("box", _failed_probe(now), slot_max=2, enabled=True), "held": 2},
        {**_device("mac", None, slot_max=4, enabled=False), "drain": True, "held": 1},
    ]
    components = [
        _row("poller", "up", device="pc", bot=None, last_seen_age_seconds=5),
        _row("waiter", "stale", device="pc", bot="codex-bot", last_seen_age_seconds=90),
        _row("spare", "down", device="pc", configured=False),
        _row("waiter", "down", device="box", bot="claude-bot", reason="no heartbeat for 12m"),
        _probe_row("box", "down", reason="exited 124: timed out"),
    ]
    snapshot = _with_devices(base, devices, components)
    snapshot["settings"] = {"results": [
        {"id": "1" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
         "applied_at": "2026-11-17T10:01:00Z", "device": "pc", "field": "slot_max", "previous": 2, "new": 3,
         "result": "applied", "error": None, "target": None, "account": None},
        {"id": "2" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T10:02:00Z",
         "applied_at": "2026-11-17T10:02:30Z", "device": "pc", "field": "doctor", "previous": None, "new": "ok",
         "result": "applied", "error": None, "target": "account", "account": "claude-1"},
        {"id": "3" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T10:03:00Z",
         "applied_at": "2026-11-17T10:03:30Z", "device": "pc", "field": "save", "previous": None, "new": "v2",
         "result": "applied", "error": None, "target": "routing", "account": None},
        {"id": "4" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T11:00:00Z",
         "applied_at": "2026-11-17T11:01:00Z", "device": "box", "field": "enabled", "previous": True, "new": False,
         "result": "refused", "error": "box holds 2 running job(s); drain it first", "target": None, "account": None},
    ]}
    return snapshot


def test_devices_panel_draws_each_device_card_with_components_and_latest_result(base: dict) -> None:
    inner = _page_devices(_rich_snapshot(base))
    assert '<span class="count">2 active devices of 3 · 5 job slots</span>' in inner
    pc, box, mac = _card(inner, "pc"), _card(inner, "box"), _card(inner, "mac")

    assert '<span class="chip muted">Main host</span>' in pc
    assert '<span class="chip warn">Finishing jobs</span>' in pc
    assert '<span class="mc-m-held">2 / 3 jobs</span>' in pc
    assert '<span class="mc-m-comp ok"><span class="mc-m-sq" aria-hidden="true"></span>poller</span>' in pc
    assert '<span class="mc-m-comp warn"><span class="mc-m-sq" aria-hidden="true"></span>waiter · codex-bot</span>' in pc
    assert "spare" not in pc
    assert "Last change (applied): max jobs 2 → 3" in pc
    assert "maxharris1" not in inner
    assert "doctor" not in pc and "v2" not in pc

    assert '<article class="mc-m-card bad" data-device="box">' in box
    assert '<span class="chip bad">Offline</span>' in box
    assert "Last change (refused): power true → false · Finish running jobs first (click Finish jobs), then turn off." in box

    assert '<article class="mc-m-card is-off" data-device="mac">' in mac
    assert '<span class="chip muted">Off</span>' in mac
    assert "No recent changes" in mac
    assert 'aria-pressed="false" disabled="">Turn on</button>' in mac
    assert 'aria-pressed="true" disabled="">Resume jobs</button>' in mac

    empty = _with_devices(base, [], [])
    empty["slots"]["machines_yml"] = "absent"
    empty_html = _page_devices(empty)
    assert '<span class="count">0 devices</span>' in empty_html
    assert '<p class="empty">no devices: machines.yml absent</p>' in empty_html


@needs_node
@pytest.mark.parametrize("case", [
    "rich", "empty", "unknown", "overrides", "pending-wait", "pending-restart", "superseded",
    "constructor", "__proto__", "toString", "hasOwnProperty", "odd-components", "every-component",
])
def test_the_script_devices_panel_is_the_server_devices_panel(tmp_path: Path, base: dict, case: str) -> None:
    if case == "rich":
        snapshot = _rich_snapshot(base)
    elif case == "empty":
        snapshot = _with_devices(base, [], [])
    elif case == "unknown":
        snapshot = _with_health(_rich_snapshot(base), CASES["unknown"])
    elif case == "overrides":
        snapshot = _rich_snapshot(base)
        snapshot["slots"]["devices"][0]["local_overrides"] = ["slot_max", "drain"]
        snapshot["slots"]["devices"][1]["local_overrides"] = ["enabled"]
    elif case == "pending-wait":
        snapshot = _rich_snapshot(base)
        snapshot["settings"]["results"] = [{
            "id": "p" * 16, "device": "pc", "field": "slot_max", "previous": 3, "new": 5,
            "result": "pending", "waiting": True, "pending": [], "applied_at": "2026-11-17T10:05:00Z",
        }]
    elif case == "pending-restart":
        snapshot = _rich_snapshot(base)
        snapshot["settings"]["results"] = [{
            "id": "r" * 16, "device": "pc", "field": "slot_max", "previous": 3, "new": 5,
            "result": "pending", "waiting": False, "pending": ["waiter-codex-bot"], "applied_at": "2026-11-17T10:05:00Z",
        }]
    elif case == "superseded":
        snapshot = _rich_snapshot(base)
        snapshot["settings"]["results"] = [{
            "id": "s" * 16, "device": "pc", "field": "slot_max", "previous": 3, "new": 5,
            "result": "superseded", "superseded_by": "t" * 16, "applied_at": "2026-11-17T10:05:00Z",
        }]
    elif case == "odd-components":
        snapshot = _rich_snapshot(base)
        snapshot["health"]["components"] += [
            _row(name, "up", device="pc", bot=bot)
            for name, bot in (("__proto__", None), ("toString", None), ("waiter", "__proto__"),
                              ("linear-listener", None), ("tunnel", None), ("waiter", "claude-bot"))]
        assert '<option value="linear-webhook">linear-webhook</option><option value="waiter:claude-bot">' in (
            _page_devices(snapshot))
    elif case == "every-component":
        snapshot = _rich_snapshot(base)
        snapshot["health"]["components"] += [_row(name, "up", device="pc") for name in health.COMPONENTS]
        offered = re.findall(r'<option value="([^"]+)">', _card(_page_devices(snapshot), "pc"))
        services = {heal.service_of(name, "claude-bot") for name in health.COMPONENTS} - {None}
        assert services <= set(offered)
    else:
        snapshot = _rich_snapshot(base)
        snapshot["slots"]["devices"][0]["name"] = case
    server_fix = _page_fix(snapshot)
    server_dev = _page_devices(snapshot)
    poll = copy.deepcopy(snapshot)
    poll["generated_at_epoch"] += 2
    out = _run_machine(tmp_path, snapshot, actions=[["poll", poll]])
    assert out["html"]["mc-fix"] == server_fix
    assert out["html"]["mc-devices"] == server_dev


def _orch_snapshot(base: dict, tmp_path: Path, **row) -> dict:
    orch = tmp_path / "orch.yml"
    orch.write_text("poll_seconds: 30\njob_states:\n  stale_minutes: 45\n", encoding="utf-8")
    snapshot = _rich_snapshot(base)
    snapshot["orch_settings"] = orch_settings.view(orch, "")
    snapshot["settings"]["results"] = [{
        "id": "w" * 16, "device": None, "target": "orch", "field": "job_states.stale_minutes", "previous": 20,
        "new": 45, "applied_at": "2026-11-17T10:05:00Z", "pending": [], "restarted": ["poller"], "version": None,
        "error": None, **row}] if row else []
    return snapshot


def _orch_inner(html: str) -> str:
    return re.search(r'<section class="panel" id="mc-orch"[^>]*>(.*?)</section>', html, flags=re.S)[1]


ORCH_ROWS = {
    "none": {},
    "applied": {"result": "applied"},
    "pending": {"result": "pending", "pending": ["poller"]},
    "superseded": {"result": "superseded", "superseded_by": "x" * 16},
    "refused": {"result": "refused", "error": "changed: the page showed 45, it is now 90"},
    "failed": {"result": "failed", "error": "restart poller exited 1; restored orch.local.yml.bak-settings-1"},
}


@needs_node
@pytest.mark.parametrize("case", [*ORCH_ROWS, "absent"])
def test_the_script_factory_settings_are_the_servers(tmp_path: Path, base: dict, case: str) -> None:
    snapshot = _orch_snapshot(base, tmp_path, **ORCH_ROWS.get(case, {}))
    if case == "absent":
        snapshot["orch_settings"] = None
    server = _orch_inner(render_pages(snapshot)["machine.html"])
    if case == "refused":
        assert "the page showed 45, it is now 90" in server
    if case == "none":
        assert server.count('type="number"') == len(orch_yml.EDITABLE)
        assert "not set, 90 is used" not in server or orch_yml.EDITABLE["job_timeout"].default == 90
    poll = copy.deepcopy(snapshot)
    poll["generated_at_epoch"] += 2
    out = _run_machine(tmp_path, snapshot, actions=[["poll", poll]], ids=["mc-fix", "mc-devices", "mc-orch"])
    assert out["html"]["mc-orch"] == server


def _save_orch(tmp_path: Path, snapshot: dict, value: str, reply: dict, *then) -> tuple[list, str]:
    field = "job_states.stale_minutes"
    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN, reply=reply, ids=["mc-fix", "mc-devices", "mc-orch"],
        actions=[["type_orch", {"field": field, "value": value}],
                 ["click_in", {"panel": "mc-orch", "field": field}], *then])
    row = re.search(rf'<div class="mc-m-kv" data-orch="{field}">.*?</div>', out["html"]["mc-orch"], flags=re.S)
    return [step["body"] for step in out["steps"] if "post" in step], row[0]


@needs_node
def test_saving_a_factory_setting_is_pending_until_its_result_lands(tmp_path: Path, base: dict) -> None:
    snapshot = _orch_snapshot(base, tmp_path)
    accepted = {"status": 202, "body": {"id": "w" * 16}}
    posts, row = _save_orch(tmp_path / "a", snapshot, "60", accepted)
    assert posts == [{"target": "orch", "field": "job_states.stale_minutes", "expect": 45, "value": 60,
                      "config": snapshot["orch_settings"]["config"]}]
    assert machine.ORCH_QUEUED in row and "applied" not in row.lower()

    later = _orch_snapshot(base, tmp_path, result="applied")
    later["generated_at_epoch"] += 2
    _, row = _save_orch(tmp_path / "b", snapshot, "60", accepted, ["poll", later])
    assert machine.ORCH_QUEUED not in row and "Applied" in row


@needs_node
def test_a_conflict_shows_the_value_shown_and_the_value_now(tmp_path: Path, base: dict) -> None:
    conflict = {"status": 409, "body": {"error": "changed", "now": 90}}
    _, row = _save_orch(tmp_path / "a", _orch_snapshot(base, tmp_path), "60", conflict)
    assert "Changed elsewhere: this page showed 45, it is now 90. Nothing was saved." in row


@needs_node
@pytest.mark.parametrize("value", ["0", "1441", "4.5", "", "x"])
def test_a_factory_setting_out_of_range_is_not_posted(tmp_path: Path, base: dict, value: str) -> None:
    posts, row = _save_orch(tmp_path / "a", _orch_snapshot(base, tmp_path), value, {"status": 202, "body": {}})
    assert posts == [] and "Enter a whole number between 1 and 1440." in row


@needs_node
def test_apply_posts_the_settings_body_and_shows_queued(tmp_path: Path, base: dict) -> None:
    snapshot = settings_snapshot(tmp_path / "settings")
    reply = {"status": 202, "body": {"id": "q" * 22}}

    same_poll = copy.deepcopy(snapshot)
    same_poll["generated_at_epoch"] += 2
    machine_out = _run_machine(
        tmp_path / "mc", snapshot, session=SIGNED_IN, reply=reply,
        actions=[
            ["type", {"device": "box", "value": "5"}],
            ["poll", same_poll],
            ["read", "after-poll"],
            ["type", {"device": "box", "value": "3"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "apply"}],
        ],
    )
    after_poll = next(step for step in machine_out["steps"] if step.get("read") == "after-poll")
    assert after_poll["slots"]["box"]["value"] == "5", "typed slot_max survives a background poll redraw"

    mc_post = next(step for step in machine_out["steps"] if "post" in step)
    assert mc_post == {
        "post": "/api/settings", "method": "POST", "csrf": "csrf-value",
        "body": {"device": "box", "field": "slot_max", "expect": 3, "value": 3},
    }
    assert '<div class="mc-m-out ok" role="status">Queued — usually applies within a minute.</div>' in _card(
        machine_out["html"]["mc-devices"], "box")
    assert "Queued" not in _card(machine_out["html"]["mc-devices"], "pc")


@needs_node
@pytest.mark.parametrize("bad", ["0", "65", "abc", ""])
def test_invalid_slots_input_shows_error_without_posting(tmp_path: Path, base: dict, bad: str) -> None:
    snapshot = _rich_snapshot(base)
    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": "unused"}},
        actions=[
            ["type", {"device": "pc", "value": bad}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
        ],
    )
    assert [step for step in out["steps"] if "post" in step] == []
    assert '<div class="mc-m-out bad" role="status">Enter a whole number between 1 and 64.</div>' in _card(
        out["html"]["mc-devices"], "pc")


@needs_node
@pytest.mark.parametrize(("status", "error", "msg"), [
    (409, "changed", "Settings changed elsewhere — please try again."),
    (403, "not-approver", "Only the factory approver can change device settings."),
    (429, "busy", "Other changes are still applying — wait a moment and try again."),
    (400, "bad-value", "Enter a whole number between 1 and 64."),
])
def test_a_settings_error_shows_inline_on_its_card(tmp_path: Path, base: dict, status: int, error: str, msg: str) -> None:
    snapshot = _rich_snapshot(base)
    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN, reply={"status": status, "body": {"error": error}},
        actions=[["click_in", {"panel": "mc-devices", "device": "pc", "field": "drain"}]],
    )
    post = next(step for step in out["steps"] if "post" in step)
    assert post == {
        "post": "/api/settings", "method": "POST", "csrf": "csrf-value",
        "body": {"device": "pc", "field": "drain", "expect": True, "value": False},
    }
    assert f'<div class="mc-m-out bad" role="status">{msg}</div>' in _card(out["html"]["mc-devices"], "pc")
    assert msg not in _card(out["html"]["mc-devices"], "box")


@needs_node
def test_the_result_replaces_queued_when_its_id_lands(tmp_path: Path, base: dict) -> None:
    snapshot = _rich_snapshot(base)
    req_id = "req-slot-max-1234"
    pending_poll = copy.deepcopy(snapshot)
    pending_poll["generated_at_epoch"] += 2
    pending_poll["settings"]["results"].append({
        "id": req_id, "device": "pc", "field": "slot_max", "previous": 3, "new": 6,
        "result": "pending", "waiting": True, "pending": [], "error": None,
        "applied_at": "2026-11-17T12:00:00Z", "target": None, "account": None,
    })
    applied_poll = copy.deepcopy(pending_poll)
    applied_poll["generated_at_epoch"] += 2
    applied_poll["slots"]["devices"][0]["slot_max"] = 6
    applied_poll["settings"]["results"][-1] = {
        **applied_poll["settings"]["results"][-1], "result": "applied", "waiting": False,
    }

    applied_poll["settings"]["results"].append({
        "id": req_id, "device": None, "field": "stop", "target": "job",
        "result": "refused", "error": "too-late", "previous": "done", "new": None,
    })
    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": req_id}},
        actions=[
            ["type", {"device": "pc", "value": "6"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["read", "queued"],
            ["poll", pending_poll],
            ["read", "pending"],
            ["poll", applied_poll],
        ],
    )
    post = next(step for step in out["steps"] if "post" in step)
    assert post["body"] == {"device": "pc", "field": "slot_max", "expect": 3, "value": 6}
    queued = next(step for step in out["steps"] if step.get("read") == "queued")
    assert "Queued — usually applies within a minute." in _card(queued["dev_html"], "pc")
    pending = next(step for step in out["steps"] if step.get("read") == "pending")
    assert '<div class="mc-m-out warn" role="status">Applying: waiting for the next check-in</div>' in _card(
        pending["dev_html"], "pc")
    final_pc = _card(out["html"]["mc-devices"], "pc")
    assert '<div class="mc-m-out ok" role="status">Saved</div>' in final_pc
    assert "Queued" not in final_pc


@needs_node
def test_an_adopted_slot_change_reads_plain_applied_once_its_waiter_restarts(tmp_path: Path, base: dict) -> None:
    entry = {**PENDING, "version": 1, "previous": 3}
    (waiting,) = settings_snapshot(tmp_path / "waiting", [entry], "adopted")["settings"]["results"]
    (adopted,) = settings_snapshot(
        tmp_path / "adopted", [entry], "adopted", seen={"codex": 1})["settings"]["results"]
    assert [(row["result"], row["pending"]) for row in (waiting, adopted)] == [
        ("pending", ["waiter-codex-bot"]), ("applied", ["waiter-codex-bot"])]
    snapshot = _rich_snapshot(base)
    snapshot["settings"]["results"] = []
    pending_poll = copy.deepcopy(snapshot)
    pending_poll["generated_at_epoch"] += 2
    pending_poll["settings"]["results"] = [waiting]
    applied_poll = copy.deepcopy(pending_poll)
    applied_poll["generated_at_epoch"] += 2
    applied_poll["slots"]["devices"][0]["slot_max"] = 2
    applied_poll["settings"]["results"] = [adopted]

    out = _run_machine(
        tmp_path / "page", snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": entry["id"]}},
        actions=[
            ["type", {"device": "pc", "value": "2"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["poll", pending_poll],
            ["read", "pending"],
            ["poll", applied_poll],
        ],
    )
    pending = next(step for step in out["steps"] if step.get("read") == "pending")
    assert ('<div class="mc-m-out warn" role="status">Applying: restarting waiter-codex-bot</div>'
            in _card(pending["dev_html"], "pc"))
    final_pc = _card(out["html"]["mc-devices"], "pc")
    assert '<div class="mc-m-out ok" role="status">Saved</div>' in final_pc
    assert "restarting" not in final_pc


def _override_snapshot(tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    db = tmp_path / "orch.db"
    make_db(db)
    fixture = Path(__file__).resolve().parent / "fixtures" / "machines_local_box.yml"
    machines = tmp_path / "machines.yml"
    machines.write_text(fixture.read_text(encoding="utf-8").replace("    enabled: false\n", "", 1), encoding="utf-8")
    (tmp_path / "machines.local.yml").write_text(
        "devices:\n"
        "  - name: box\n"
        "    slot_max: 5\n"
        "  - name: pc\n"
        "    drain: false\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    store = health.HealthStore(db, devices={"box", "pc", "mac"}, clock=lambda: NOW - 40, uptime=lambda: None)
    store.checked(health.DEVICE_PROBE, "pc", pid=7, interval=60)
    return collect_snapshot(db, tmp_path / "unused.log", now=NOW, machines_path=machines)


@needs_node
def test_a_local_override_stays_editable_from_the_dashboard(tmp_path: Path, monkeypatch) -> None:
    snapshot = _override_snapshot(tmp_path, monkeypatch)

    server_dev = _page_devices(snapshot)
    server_box = _card(server_dev, "box")
    server_pc = _card(server_dev, "pc")
    assert 'data-field="slot_max" aria-label="Max jobs for box" value="5" disabled=""' in server_box
    assert 'data-locked="slot_max"' not in server_box
    assert 'data-locked="drain"' not in server_pc
    assert 'data-locked="enabled"' not in server_pc

    out = _run_machine(
        tmp_path / "js", snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": "req-local"}},
        actions=[
            ["read", "unlocked"],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "apply"}],
        ],
    )
    unlocked = next(step for step in out["steps"] if step.get("read") == "unlocked")
    assert unlocked["slots"]["box"]["disabled"] is False
    assert [step["body"] for step in out["steps"] if "post" in step] == [
        {"device": "box", "field": "slot_max", "expect": 5, "value": 5},
    ]


@needs_node
@pytest.mark.parametrize("panel", ["mc-devices", "mc-fix"], ids=["card", "fault"])
def test_disable_on_a_busy_device_shows_the_refusal(tmp_path: Path, base: dict, panel: str) -> None:
    snapshot = _rich_snapshot(base)
    snapshot["settings"]["results"] = []
    req_id = "refuse-box-0001"
    refusal = "box holds 2 running job(s); drain it first"
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2
    later["settings"]["results"] = [{
        "id": req_id, "device": "box", "field": "enabled", "previous": True, "new": False,
        "result": "refused", "error": refusal, "applied_at": "2026-11-17T12:05:00Z",
        "target": None, "account": None,
    }]

    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": req_id}},
        actions=[
            ["click_in", {"panel": panel, "device": "box", "field": "enabled"}],
            ["read", "queued"],
            ["poll", later],
        ],
    )
    post = next(step for step in out["steps"] if "post" in step)
    assert post == {
        "post": "/api/settings", "method": "POST", "csrf": "csrf-value",
        "body": {"device": "box", "field": "enabled", "expect": True, "value": False},
    }
    queued = next(step for step in out["steps"] if step.get("read") == "queued")
    assert "Queued — usually applies within a minute." in _card(queued["dev_html"], "box")
    assert "Queued — usually applies within a minute." in queued["fix_html"]
    expected = "Could not apply: Finish running jobs first (click Finish jobs), then turn off."
    assert f'<div class="mc-m-out bad" role="status">{expected}</div>' in _card(out["html"]["mc-devices"], "box")
    assert f'<span class="mc-m-out bad" role="status">{expected}</span>' in out["html"]["mc-fix"]


@needs_node
def test_signed_out_disables_levers_and_shows_sign_in(tmp_path: Path, base: dict) -> None:
    snapshot = _rich_snapshot(base)
    out = _run_machine(
        tmp_path, snapshot, session={"signed_in": False}, reply={"status": 202, "body": {"id": "never"}},
        actions=[
            ["read", "out"],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "drain"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "enabled"}],
            ["click_in", {"panel": "mc-fix", "device": "box", "field": "enabled"}],
        ],
    )
    assert "Sign in with GitHub" in out["text"]["mc-devices"]
    assert [step for step in out["steps"] if "post" in step] == []
    state = next(step for step in out["steps"] if step.get("read") == "out")
    assert all(info["disabled"] and info["disabled_attr"] for info in state["slots"].values())
    clicks = [step for step in out["steps"] if "clicked" in step]
    assert len(clicks) == 4 and all(c["disabled"] and c["disabled_attr"] for c in clicks)


@needs_node
def test_overlapping_disable_and_drain_preserve_both_results_and_scope_fault_status(tmp_path: Path, base: dict) -> None:
    snapshot = _rich_snapshot(base)
    snapshot["settings"]["results"] = []
    refusal = "box holds 2 running job(s); drain it first"
    poll1 = copy.deepcopy(snapshot)
    poll1["generated_at_epoch"] += 2
    poll1["settings"]["results"] = [
        {"id": "req-disable-1", "device": "box", "field": "enabled", "previous": True, "new": False,
         "result": "refused", "error": refusal, "applied_at": "2026-11-17T12:05:00Z",
         "target": None, "account": None},
        {"id": "req-drain-2", "device": "box", "field": "drain", "previous": False, "new": True,
         "result": "pending", "waiting": False, "pending": ["waiter-cursor-bot"], "error": None,
         "applied_at": "2026-11-17T12:05:05Z", "target": None, "account": None},
    ]
    poll2 = copy.deepcopy(poll1)
    poll2["generated_at_epoch"] += 2
    poll2["slots"]["devices"][1]["drain"] = True
    poll2["settings"]["results"][1] = {
        **poll2["settings"]["results"][1], "result": "applied", "pending": [], "applied_at": "2026-11-17T12:06:00Z",
    }

    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN,
        reply=[{"status": 202, "body": {"id": "req-disable-1"}}, {"status": 202, "body": {"id": "req-drain-2"}}],
        actions=[
            ["click_in", {"panel": "mc-fix", "device": "box", "field": "enabled"}],
            ["read", "after-disable"],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "drain"}],
            ["read", "after-drain"],
            ["poll", poll1],
            ["read", "after-poll-1"],
            ["poll", poll2],
        ],
    )
    posts = [step for step in out["steps"] if "post" in step]
    assert posts == [
        {"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
         "body": {"device": "box", "field": "enabled", "expect": True, "value": False}},
        {"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
         "body": {"device": "box", "field": "drain", "expect": False, "value": True}},
    ]
    after_disable = next(step for step in out["steps"] if step.get("read") == "after-disable")
    assert "Queued — usually applies within a minute." in after_disable["fix_html"]
    after_drain = next(step for step in out["steps"] if step.get("read") == "after-drain")
    assert "Queued — usually applies within a minute." in after_drain["fix_html"]

    friendly_refusal = "Finish running jobs first (click Finish jobs), then turn off."
    after_poll_1 = next(step for step in out["steps"] if step.get("read") == "after-poll-1")
    box_poll_1 = _ctl(_card(after_poll_1["dev_html"], "box"))
    assert f"power: Could not apply: {friendly_refusal}" in box_poll_1
    assert "finish jobs: Applying: restarting waiter-cursor-bot" in box_poll_1
    assert f'<span class="mc-m-out bad" role="status">Could not apply: {friendly_refusal}</span>' in after_poll_1["fix_html"]
    assert "restarting" not in after_poll_1["fix_html"]

    box_poll_2 = _ctl(_card(out["html"]["mc-devices"], "box"))
    assert f"power: Could not apply: {friendly_refusal}" in box_poll_2
    assert "finish jobs: Saved" in box_poll_2
    assert f'<span class="mc-m-out bad" role="status">Could not apply: {friendly_refusal}</span>' in out["html"]["mc-fix"]
    assert "Saved" not in out["html"]["mc-fix"]


@needs_node
def test_drain_slots_and_enable_feedback_never_label_the_disable_fault_action(tmp_path: Path, base: dict) -> None:
    snap1 = _rich_snapshot(base)
    snap1["settings"]["results"] = []
    snap1["slots"]["devices"][1]["slot_max"] = 6
    poll1 = copy.deepcopy(snap1)
    poll1["generated_at_epoch"] += 2
    poll1["slots"]["devices"][1]["slot_max"] = 4
    poll1["settings"]["results"] = [
        {"id": "req-slots-1", "device": "box", "field": "slot_max", "previous": 6, "new": 4,
         "result": "applied", "error": None, "applied_at": "2026-11-17T12:05:00Z", "target": None, "account": None},
        {"id": "req-drain-2", "device": "box", "field": "drain", "previous": False, "new": True,
         "result": "pending", "waiting": False, "pending": ["waiter-cursor-bot"], "error": None,
         "applied_at": "2026-11-17T12:05:05Z", "target": None, "account": None},
    ]
    out1 = _run_machine(
        tmp_path / "slots-drain", snap1, session=SIGNED_IN,
        reply=[{"status": 202, "body": {"id": "req-slots-1"}}, {"status": 202, "body": {"id": "req-drain-2"}}],
        actions=[
            ["type", {"device": "box", "value": "4"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "apply"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "drain"}],
            ["poll", poll1],
        ],
    )
    box_ctl = _ctl(_card(out1["html"]["mc-devices"], "box"))
    assert "max jobs: Saved" in box_ctl
    assert "finish jobs: Applying: restarting waiter-cursor-bot" in box_ctl
    assert '<span class="mc-m-out" role="status"></span>' in out1["html"]["mc-fix"]
    assert "Saved" not in out1["html"]["mc-fix"] and "restarting" not in out1["html"]["mc-fix"]

    snap2 = _rich_snapshot(base)
    snap2["settings"]["results"] = []
    snap2["slots"]["devices"][1]["enabled"] = False
    poll2 = copy.deepcopy(snap2)
    poll2["generated_at_epoch"] += 2
    poll2["slots"]["devices"][1]["enabled"] = True
    poll2["settings"]["results"] = [
        {"id": "req-enable-1", "device": "box", "field": "enabled", "previous": False, "new": True,
         "result": "applied", "error": None, "applied_at": "2026-11-17T12:06:00Z", "target": None, "account": None},
    ]
    out2 = _run_machine(
        tmp_path / "enable", snap2, session=SIGNED_IN, reply={"status": 202, "body": {"id": "req-enable-1"}},
        actions=[
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "enabled"}],
            ["poll", poll2],
        ],
    )
    posts2 = [step for step in out2["steps"] if "post" in step]
    assert posts2 == [
        {"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
         "body": {"device": "box", "field": "enabled", "expect": False, "value": True}},
    ]
    assert "Turn off box" in out2["html"]["mc-fix"]
    assert '<span class="mc-m-out" role="status"></span>' in out2["html"]["mc-fix"]
    assert "Saved" not in out2["html"]["mc-fix"]
    assert "Saved" in _ctl(_card(out2["html"]["mc-devices"], "box"))


@needs_node
def test_overlapping_same_field_and_errors_do_not_drop_accepted_request(tmp_path: Path, base: dict) -> None:
    snap1 = _rich_snapshot(base)
    snap1["settings"]["results"] = []
    poll1 = copy.deepcopy(snap1)
    poll1["generated_at_epoch"] += 2
    poll1["slots"]["devices"][0]["slot_max"] = 5
    poll1["settings"]["results"] = [
        {"id": "req-s1", "device": "pc", "field": "slot_max", "previous": 3, "new": 4,
         "result": "superseded", "superseded_by": "req-s2", "error": None,
         "applied_at": "2026-11-17T12:05:00Z", "target": None, "account": None},
        {"id": "req-s2", "device": "pc", "field": "slot_max", "previous": 3, "new": 5,
         "result": "applied", "error": None, "applied_at": "2026-11-17T12:05:05Z",
         "target": None, "account": None},
    ]
    out1 = _run_machine(
        tmp_path / "same-field", snap1, session=SIGNED_IN,
        reply=[{"status": 202, "body": {"id": "req-s1"}}, {"status": 202, "body": {"id": "req-s2"}}],
        actions=[
            ["type", {"device": "pc", "value": "4"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["type", {"device": "pc", "value": "abc"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["type", {"device": "pc", "value": "5"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["poll", poll1],
        ],
    )
    posts1 = [step for step in out1["steps"] if "post" in step]
    assert posts1 == [
        {"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
         "body": {"device": "pc", "field": "slot_max", "expect": 3, "value": 4}},
        {"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
         "body": {"device": "pc", "field": "slot_max", "expect": 3, "value": 5}},
    ]
    pc_ctl = _ctl(_card(out1["html"]["mc-devices"], "pc"))
    assert "Replaced by a newer change" in pc_ctl
    assert "Saved" in pc_ctl

    snap2 = _rich_snapshot(base)
    snap2["settings"]["results"] = []
    refusal = "box holds 2 running job(s); drain it first"
    poll2 = copy.deepcopy(snap2)
    poll2["generated_at_epoch"] += 2
    poll2["settings"]["results"] = [
        {"id": "req-dis-1", "device": "box", "field": "enabled", "previous": True, "new": False,
         "result": "refused", "error": refusal, "applied_at": "2026-11-17T12:05:00Z",
         "target": None, "account": None},
    ]
    out2 = _run_machine(
        tmp_path / "conflict", snap2, session=SIGNED_IN,
        reply=[{"status": 202, "body": {"id": "req-dis-1"}}, {"status": 409, "body": {"error": "changed"}}],
        actions=[
            ["click_in", {"panel": "mc-fix", "device": "box", "field": "enabled"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "drain"}],
            ["poll", poll2],
        ],
    )
    box_ctl = _ctl(_card(out2["html"]["mc-devices"], "box"))
    assert "power: Could not apply: Finish running jobs first (click Finish jobs), then turn off." in box_ctl
    assert "finish jobs: Settings changed elsewhere — please try again." in box_ctl
    assert '<span class="mc-m-out bad" role="status">Could not apply: Finish running jobs first (click Finish jobs), then turn off.</span>' in out2["html"]["mc-fix"]


@needs_node
def test_read_only_mode_disables_every_control_in_server_and_script_markup(tmp_path: Path, base: dict) -> None:
    snapshot = _rich_snapshot(base)
    server_dev = _page_devices(snapshot)
    server_fix = _page_fix(snapshot)
    assert "Sign in with GitHub to manage devices." in server_dev
    dev_controls = re.findall(r"<(?:input|button|select)\b[^>]*>", server_dev)
    fix_controls = re.findall(r"<(?:input|button|select)\b[^>]*>", server_fix)
    assert dev_controls and fix_controls
    assert all(' disabled=""' in tag for tag in dev_controls + fix_controls)
    assert re.findall(r'data-locked="([^"]*)"', server_dev) == ["restart"]
    assert "data-locked=" not in server_fix

    out = _run_machine(
        tmp_path, snapshot, session=None, reply={"status": 202, "body": {"id": "never"}},
        actions=[
            ["read", "ro"],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "apply"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "drain"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "enabled"}],
            ["click_in", {"panel": "mc-fix", "device": "box", "field": "enabled"}],
        ],
    )
    assert "Sign in with GitHub to manage devices." in out["text"]["mc-devices"]
    state = next(step for step in out["steps"] if step.get("read") == "ro")
    assert state["slots"] and all(info["disabled"] is True and info["disabled_attr"] is True for info in state["slots"].values())
    clicks = [step for step in out["steps"] if "clicked" in step]
    assert len(clicks) == 4 and all(c["disabled"] is True and c["disabled_attr"] is True for c in clicks)
    assert [step for step in out["steps"] if "post" in step] == []
    assert re.findall(r'<div class="mc-m-out[^"]*" role="status">.*?</div>', out["html"]["mc-devices"], flags=re.S) == [
        '<div class="mc-m-out" role="status"></div>'
    ] * 3
    assert re.findall(r'<span class="mc-m-out[^"]*" role="status">.*?</span>', out["html"]["mc-fix"], flags=re.S) == [
        '<span class="mc-m-out" role="status"></span>'
    ]
    assert out["html"]["mc-devices"] == server_dev
    assert out["html"]["mc-fix"] == server_fix


def test_each_device_card_offers_restart_and_update_code(base: dict) -> None:
    inner = _page_devices(_rich_snapshot(base))
    pc, box, mac = _card(inner, "pc"), _card(inner, "box"), _card(inner, "mac")
    assert 'data-field="bootstrap" disabled="">Repair setup</button>' in pc
    assert 'data-field="update-code" disabled="">Update software</button>' in pc
    assert (
        '<select class="mc-m-in mc-m-pick" data-field="component" aria-label="Service to restart on pc" disabled="">'
        '<option value="">Choose a service…</option><option value="waiters">All workers</option>'
        '<option value="poller">poller</option><option value="waiter:codex-bot">waiter · codex-bot</option>'
        '</select></label><button class="mc-m-btn" type="button" data-field="restart" disabled="">Restart</button>'
    ) in pc
    assert "must be online" not in pc
    assert ('<option value="">Choose a service…</option><option value="waiters">All workers</option>'
            '<option value="waiter:claude-bot">waiter · claude-bot</option></select>') in box
    assert ('<div class="mc-m-locks"><p class="mc-m-lock" data-locked="restart">'
            'box must be online to run repair, update, or restart.</p></div>') in box
    assert '<option value="">Choose a service…</option></select>' in mac


def _device_result(req_id: str, target: str, result: str, **extra) -> dict:
    field = "code" if target == "update-code" else "waiters"
    return {"id": req_id, "actor": "maxharris1", "requested_at": "2026-11-17T12:00:00Z",
            "applied_at": "2026-11-17T12:00:30Z", "device": "pc", "field": field, "previous": None,
            "new": None, "target": target, "result": result, "error": None, "restarted": [], "pending": [],
            **extra}


@needs_node
def test_a_device_out_of_reach_cannot_restart_or_update_code(tmp_path: Path, base: dict) -> None:
    out = _run_machine(
        tmp_path, _rich_snapshot(base), session=SIGNED_IN, reply={"status": 202, "body": {"id": "never"}},
        actions=[
            ["read", "signed-in"],
            ["choose", {"device": "box", "value": "waiters"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "restart"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "update-code"}],
        ],
    )
    state = next(step for step in out["steps"] if step.get("read") == "signed-in")["ctl"]
    for field in ("component", "restart", "update-code"):
        assert state["box"][field]["disabled"] is True and state["box"][field]["disabled_attr"] is True, field
        assert state["pc"][field]["disabled"] is False and state["pc"][field]["disabled_attr"] is False, field
    assert [step for step in out["steps"] if "post" in step] == []
    clicks = [step for step in out["steps"] if "clicked" in step]
    assert len(clicks) == 2 and all(c["disabled"] and c["disabled_attr"] for c in clicks)
    box = _card(out["html"]["mc-devices"], "box")
    assert '<p class="mc-m-lock" data-locked="restart">box must be online to run repair, update, or restart.</p>' in box
    assert '<div class="mc-m-out" role="status"></div>' in box


DEVICE_OUTCOMES = {
    "restart": [
        ({"result": "applied", "restarted": ["waiter-claude-bot"]}, "ok", "Done · restarted waiter-claude-bot"),
        ({"result": "pending", "pending": ["waiter-codex-bot owned by codex-1"]}, "warn",
         "Applying: waiter-codex-bot owned by codex-1"),
        ({"result": "refused", "error": "waiter-claude-bot held stopped"}, "bad",
         "Could not apply: waiter-claude-bot held stopped"),
    ],
    "update-code": [
        ({"result": "applied", "previous": "abc1234", "new": "def5678"}, "ok", "Done · updated to def5678"),
        ({"result": "applied", "previous": "abc1234", "new": "def5678", "pending": ["waiter-codex-bot"]}, "ok",
         "Done · updated to def5678"),
        ({"result": "pending", "error": "a device deploy pass is running"}, "warn",
         "Applying: a device deploy pass is running"),
        ({"result": "refused", "error": "conflict: local changes in lib/heal.py"}, "bad",
         "Could not apply: conflict: local changes in lib/heal.py"),
        ({"result": "failed", "new": "def5678", "pending": ["waiter-codex-bot"],
          "error": "restart waiter-claude-bot exited 1"}, "bad",
         "Could not apply: restarting waiter-codex-bot · restart waiter-claude-bot exited 1"),
    ],
}
DEVICE_POSTS = {
    "restart": {"target": "restart", "device": "pc", "component": "waiters"},
    "update-code": {"target": "update-code", "device": "pc"},
}


@needs_node
@pytest.mark.parametrize(("target", "row", "tone", "text"), [
    (target, row, tone, text) for target, outcomes in DEVICE_OUTCOMES.items() for row, tone, text in outcomes
])
def test_restart_and_update_code_post_then_show_their_result(
    tmp_path: Path, base: dict, target: str, row: dict, tone: str, text: str,
) -> None:
    snapshot = _rich_snapshot(base)
    req_id = f"req-{target}-0001"
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2
    later["settings"]["results"].append(_device_result(req_id, target, **row))
    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": req_id}},
        actions=[
            ["choose", {"device": "pc", "value": "waiters"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": target}],
            ["read", "queued"],
            ["poll", later],
            ["read", "result"],
        ],
    )
    posts = [step for step in out["steps"] if "post" in step]
    assert posts == [{"post": "/api/settings", "method": "POST", "csrf": "csrf-value", "body": DEVICE_POSTS[target]}]
    queued = next(step for step in out["steps"] if step.get("read") == "queued")
    assert ('<div class="mc-m-out ok" role="status">Queued — usually applies within a minute.</div>'
            in _card(queued["dev_html"], "pc"))
    result = next(step for step in out["steps"] if step.get("read") == "result")
    assert result["ctl"]["pc"]["component"]["value"] == "waiters", "the chosen component survives a poll"
    assert f'<div class="mc-m-out {tone}" role="status">{text}</div>' in _card(out["html"]["mc-devices"], "pc")
    assert f'<div class="mc-m-out {tone}" role="status">{text}</div>' in _card(_page_devices(later), "pc")


@needs_node
def test_restart_without_a_component_says_so_and_posts_nothing(tmp_path: Path, base: dict) -> None:
    out = _run_machine(
        tmp_path, _rich_snapshot(base), session=SIGNED_IN, reply={"status": 202, "body": {"id": "never"}},
        actions=[["click_in", {"panel": "mc-devices", "device": "pc", "field": "restart"}]],
    )
    assert [step for step in out["steps"] if "post" in step] == []
    assert ('<div class="mc-m-out bad" role="status">Choose a service to restart first.</div>'
            in _card(out["html"]["mc-devices"], "pc"))


@needs_node
@pytest.mark.parametrize("target", sorted(DEVICE_POSTS))
@pytest.mark.parametrize(("status", "error", "msg"), [
    (400, "bad-value", "Enter a whole number between 1 and 64."),
    (403, "not-approver", "Only the factory approver can change device settings."),
    (404, "not-in-snapshot", "not-in-snapshot"),
])
def test_a_restart_or_update_code_error_shows_inline(
    tmp_path: Path, base: dict, target: str, status: int, error: str, msg: str,
) -> None:
    out = _run_machine(
        tmp_path, _rich_snapshot(base), session=SIGNED_IN, reply={"status": status, "body": {"error": error}},
        actions=[
            ["choose", {"device": "pc", "value": "waiters"}],
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": target}],
        ],
    )
    assert [step["body"] for step in out["steps"] if "post" in step] == [DEVICE_POSTS[target]]
    assert f'<div class="mc-m-out bad" role="status">{msg}</div>' in _card(out["html"]["mc-devices"], "pc")


RESTART_PENDING = '<div class="mc-m-out warn" role="status">Applying: waiter-codex-bot owned by codex-1</div>'


@needs_node
@pytest.mark.parametrize(("later", "note"), [
    ([], "Last change (applied): max jobs 2 → 3"),
    ([{"id": "d" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T12:05:00Z",
       "applied_at": "2026-11-17T12:05:30Z", "device": "pc", "field": "drain", "previous": False, "new": True,
       "result": "applied", "error": None, "target": None, "account": None}],
     "Last change (applied): finish jobs false → true"),
])
def test_a_reload_shows_the_latest_restart_answer_beside_the_lever_note(
    tmp_path: Path, base: dict, later: list[dict], note: str,
) -> None:
    snapshot = _rich_snapshot(base)
    snapshot["settings"]["results"].append(_device_result(
        "r" * 16, "restart", "pending", field="waiter-codex-bot", pending=["waiter-codex-bot owned by codex-1"]))
    snapshot["settings"]["results"] += later
    server = _page_devices(snapshot)
    signed_in = _run_machine(tmp_path / "in", snapshot, session=SIGNED_IN)["html"]["mc-devices"]
    for pc in (_card(server, "pc"), _card(signed_in, "pc")):
        assert f'<p class="mc-m-card-note">{note}</p>' in pc
        assert RESTART_PENDING in pc
    assert _run_machine(tmp_path / "out", snapshot)["html"]["mc-devices"] == server


def _applier_row(tmp_path: Path, **host: object) -> dict:
    r = Restarts(tmp_path, **host)
    r.request("waiters")
    r.only()
    (row,) = dashboard._settings_results(r.box.state / settings_apply.AUDIT_NAME, None)
    return row


@needs_node
@pytest.mark.parametrize(("host", "tone", "text"), [
    ({"held": frozenset({"waiter:claude-bot"})}, "ok",
     "Done · restarted waiter-codex-bot · waiter-claude-bot held stopped"),
    ({"owned": frozenset({"waiter:claude-bot"}), "held": frozenset({"waiter:claude-bot"})}, "warn",
     "Applying: waiter-codex-bot owned by another account (no self-heal pass names it)"
     " · waiter-claude-bot held stopped"),
    ({"owned": frozenset({"waiter:claude-bot"})}, "warn",
     "Applying: restarted waiter-claude-bot"
     " · waiter-codex-bot owned by another account (no self-heal pass names it)"),
    ({"codes": [1, 0]}, "bad",
     "Could not apply: restarted waiter-claude-bot, waiter-codex-bot · restart waiter-claude-bot exited 1"),
    ({"owned": frozenset({"waiter:claude-bot"}), "codes": [1]}, "bad",
     "Could not apply: restarted waiter-claude-bot"
     " · waiter-codex-bot owned by another account (no self-heal pass names it)"
     " · restart waiter-claude-bot exited 1"),
])
@pytest.mark.usefixtures("local_overlay")
def test_a_mixed_all_waiters_restart_names_what_ran_and_why_the_rest_did_not(
    tmp_path: Path, base: dict, host: dict, tone: str, text: str,
) -> None:
    row = _applier_row(tmp_path / "applier", **host)
    snapshot = _rich_snapshot(base)
    box = snapshot["slots"]["devices"][1]
    box["probe"] = snapshot["slots"]["devices"][0]["probe"]
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 2
    later["settings"]["results"] += [row, {
        **_device_result("u" * 16, "update-code", "applied", previous="abc1234", new="def5678"), "device": "box"}]
    out = _run_machine(
        tmp_path / "page", snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": row["id"]}},
        actions=[
            ["choose", {"device": "box", "value": "waiters"}],
            ["click_in", {"panel": "mc-devices", "device": "box", "field": "restart"}],
            ["poll", later],
        ],
    )
    assert [step["body"] for step in out["steps"] if "post" in step] == [
        {"target": "restart", "device": "box", "component": "waiters"}]
    assert f'<div class="mc-m-out {tone}" role="status">{text}</div>' in _card(out["html"]["mc-devices"], "box")
    reload = copy.deepcopy(snapshot)
    reload["settings"]["results"].append(row)
    assert f'<div class="mc-m-out {tone}" role="status">{text}</div>' in _card(_page_devices(reload), "box")


def _faulty_machine(base: dict) -> dict:
    snapshot = _rich_snapshot(base)
    now = snapshot["generated_at_epoch"]
    long = "orch-checkout-" * 12
    snapshot["health"]["code_version"] = "abc1234"
    snapshot["health"]["components"] += [
        _row("listener", "up", device="pc", stale_code=True, version="old1111",
             heal={"decision": "skip", "code": "backoff", "reason": f"3 restarts in 30m, backing off {long}",
                   "until": now + 1800, "decided_age_seconds": 10}),
        _row("dashboard", "up", device="pc", bot=None),
        _row("dashboard-push", "up", device="pc", bot=None),
    ]
    snapshot["slots"]["devices"][1]["probe"]["error"] = f"exited 124: {long}timed out after 10 seconds"
    snapshot["ci_pool"]["reads"] = [{"repo": "acme/web", "read_at": now - 90, "age_seconds": 90, "ok": False,
                                     "error": f"GitHubAdapterError: {long}"}]
    snapshot["poller"]["log"]["tail"] += [f"ci board: acme/web runners unavailable: GitHubAdapterError: {long}",
                                          "WARNING memory read mac: /proc/meminfo missing"]
    snapshot["poller"]["linear_webhook"] = {"last_received_age_seconds": 3600, "last_event": "Issue.update",
                                            "listener_age_seconds": 7200, "dirty": 0, "warning": None,
                                            "note": None}
    snapshot["feeder"] = {"eligible": 4, "fed": 3, "waiting_capacity": 1, "waiting_blocked": 0, "items": []}
    return snapshot


def _section(html: str, ident: str) -> str:
    match = re.search(rf'<section class="panel" id="{ident}" aria-label="[^"]*">(.*?)</section>', html, flags=re.S)
    assert match, f"machine.html draws #{ident}"
    return match.group(1)


def _pipes(inner: str) -> list[list[str]]:
    return [re.findall(r">([^<]+)<", row) for row in re.findall(r'<div class="mc-m-kv">(.*?</span>)</div>', inner)]


def test_plumbing_reads_each_row_from_the_snapshot(base: dict) -> None:
    inner = _section(render_pages(_faulty_machine(base))["machine.html"], "mc-plumb")
    assert re.match(r'<h2><span>Plumbing</span><span class="count">how tickets get in and out</span></h2>', inner)
    assert _pipes(inner) == [
        ["poll", "unknown", "cycle time unknown (live push off)"],
        ["poll errors", "1", " in the last hour · ", "2", " in 24 h · latest: poll:PollCycleError 30s ago"],
        ["Linear budget", "ok", "0", " deferrals in the last hour · 0 limit hits · 1,250 req/h, 1,500,000 complexity/h"],
        ["Linear webhook", "ok", "last received 1h 00m ago (Issue.update) · nothing missed by the last reconcile"],
        ["feeder", "ok", "3 fed · 4 labelled ready · 1 waiting for a slot · 0 blocked · dirty queue 0"],
        ["dashboard", "up", "dashboard and dashboard-push are up · the log was written 10s before this snapshot"],
    ]


def test_plumbing_says_what_has_not_run_or_is_down(base: dict) -> None:
    snapshot = _with_health(base, {"known": True, "error": None, "components": [
        _row("dashboard", "up", device="pc", bot=None), _row("dashboard-push", "down", device="pc", bot=None)]})
    snapshot["poller"]["linear_budget"] = None
    snapshot["poller"]["log"] = {"present": False, "age_seconds": None, "tail": []}
    snapshot["poller"]["linear_webhook"] = {"last_received_age_seconds": None, "last_event": None,
                                            "listener_age_seconds": 60, "dirty": 2, "note": None,
                                            "warning": "Linear webhook missed 1 delivery in 24h"}
    snapshot["feeder"] = None
    rows = {row[0]: row[1:] for row in _pipes(_section(render_pages(snapshot)["machine.html"], "mc-plumb"))}
    assert rows["Linear budget"] == ["unknown", "no Linear budget read"]
    assert rows["Linear webhook"] == ["missed", "never received · Linear webhook missed 1 delivery in 24h"]
    assert rows["feeder"] == ["none", "no feeder has run here"]
    assert rows["dashboard"] == ["down", "dashboard up, dashboard-push down · poller.log is absent"]


def test_poller_log_shows_errors_and_warnings_newest_first_behind_show_all(base: dict) -> None:
    snapshot = _faulty_machine(base)
    inner = _section(render_pages(snapshot)["machine.html"], "mc-log")
    flagged, rest = inner.split('<details class="mc-m-all">')
    assert re.findall(r'<div class="(\w+)">([^<]+)</div>', flagged) == [
        ("warn", "WARNING memory read mac: /proc/meminfo missing"),
        ("bad", snapshot["poller"]["log"]["tail"][-2]),
    ]
    assert "<summary>Show all 52 lines</summary>" in rest
    assert re.findall(r"<div(?: class=\"\w+\")?>([^<]+)</div>", rest) == snapshot["poller"]["log"]["tail"][::-1]


@pytest.mark.parametrize(("log", "line"), [
    ({"present": True, "age_seconds": 3, "tail": ["cycle ok"]}, "no errors or warnings in the last 1 line"),
    ({"present": True, "age_seconds": 3, "tail": []}, "poller.log is empty"),
    ({"present": False, "age_seconds": None, "tail": []}, "poller.log is absent"),
])
def test_a_quiet_or_missing_log_says_so(base: dict, log: dict, line: str) -> None:
    snapshot = copy.deepcopy(base)
    snapshot["poller"]["log"] = log
    assert f'<p class="empty">{line}</p>' in _section(render_pages(snapshot)["machine.html"], "mc-log")


def _plumbing_cases(base: dict) -> dict:
    absent = copy.deepcopy(base)
    absent["poller"]["log"] = {"present": False, "age_seconds": None, "tail": []}
    absent["poller"]["linear_budget"] = None
    drift = _with_health(base, {"dashboard_http_script": {
        "status": "different", "warning": "Dashboard HTTP script differs from checkout. Run dashboard-http-service.sh install as root.",
    }})
    return {"faulty": _faulty_machine(base), "base": base, "absent": absent, "drift": drift}


@needs_node
@pytest.mark.parametrize("case", ["faulty", "base", "absent", "drift"])
def test_the_script_plumbing_and_log_are_the_server_panels(tmp_path: Path, base: dict, case: str) -> None:
    snapshot = _plumbing_cases(base)[case]
    html = render_pages(snapshot)["machine.html"]
    poll = copy.deepcopy(snapshot)
    poll["generated_at_epoch"] += 2
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                      ["mc-plumb", "mc-log"], [["poll", poll]])
    assert out["html"]["mc-plumb"] == _section(html, "mc-plumb")
    assert out["html"]["mc-log"] == _section(html, "mc-log")


ARTBOARD_SAMPLES = ("6450e95", "63a5ee2", "110 fed", "197 labelled", "Aut0", "Nov 26", "slot_max 4 → 6", "14 slots",
                    "163 to 247", "Attachment.update", "1d 14h", "45756814271", "eb385139", "48d4ddc5e1fb",
                    "maxharris1/factory", "12 components", "24 slots", "18 components", "3 things")


@needs_node
@pytest.mark.parametrize("case", ["faulty", "healthy"])
def test_no_artboard_sample_or_placeholder_on_the_machine_page(tmp_path: Path, base: dict, case: str) -> None:
    snapshot = _faulty_machine(base) if case == "faulty" else _with_health(base, CASES["healthy"])
    panels = ["mc-fix", "mc-devices", "mc-plumb", "mc-log"]
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                      panels, [])
    page = re.sub(r"<script.*?</script>", "", render_pages(snapshot)["machine.html"], flags=re.S)
    for name, html in [("server", page), *((f"script #{p}", out["html"][p]) for p in panels)]:
        text = _text(html)
        assert not re.search(r"\[[^\]]*\]", text), (name, re.search(r"\[[^\]]*\]", text))
        assert not re.search(r"\bNEW\b", text), name
        for sample in ARTBOARD_SAMPLES:
            assert sample not in text, (name, sample)


UNBROKEN_REPO = "north/interdepartmentalnotificationdeliveryconfiguration"
UNBROKEN_URL = f"https://api.github.com/repos/{UNBROKEN_REPO}/actions/runners/registrationtokenforselfhostedrunners"


def _unbroken_machine(base: dict) -> dict:
    snapshot = _faulty_machine(base)
    listener = next(row for row in snapshot["health"]["components"] if row["component"] == "listener")
    listener["heal"]["reason"] = f"backing off {UNBROKEN_URL}"
    snapshot["slots"]["devices"][1]["probe"]["error"] = f"exited 124: {UNBROKEN_URL}"
    snapshot["ci_pool"]["reads"][0].update(repo=UNBROKEN_REPO, error=f"GitHubAdapterError: {UNBROKEN_URL}")
    snapshot["poller"]["errors"]["recent"][0]["error"] = UNBROKEN_URL
    snapshot["poller"]["log"]["tail"].append(f"ERROR ci board: {UNBROKEN_URL}")
    snapshot["poller"]["linear_webhook"]["warning"] = f"Linear webhook missed {UNBROKEN_URL}"
    snapshot["settings"]["results"][-1]["error"] = UNBROKEN_URL
    return snapshot


def test_the_unbroken_machine_draws_each_long_string(base: dict) -> None:
    text = _text(render_pages(_unbroken_machine(base))["machine.html"])
    assert text.count(UNBROKEN_URL) >= 7 and UNBROKEN_REPO in text.replace(UNBROKEN_URL, "")


FEEDER_COUNTS = {"eligible": " labelled ready", "waiting_capacity": " waiting for a slot",
                 "waiting_blocked": " blocked"}


@needs_node
@pytest.mark.parametrize("key", FEEDER_COUNTS)
def test_a_feeder_without_a_count_shows_a_dash(tmp_path: Path, base: dict, key: str) -> None:
    snapshot = _faulty_machine(base)
    del snapshot["feeder"][key]
    plumb = _section(render_pages(snapshot)["machine.html"], "mc-plumb")
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                      ["mc-plumb"], [])
    assert out["html"]["mc-plumb"] == plumb
    feeder = {row[0]: row[1:] for row in _pipes(plumb)}["feeder"]
    assert f"—{FEEDER_COUNTS[key]}" in feeder[1], feeder


def _dashboard_pipe(html: str) -> list[str]:
    return {row[0]: row[1:] for row in _pipes(html)}["dashboard"]


@needs_node
def test_the_dashboard_pipe_ages_with_the_snapshot_as_needs_fixing_does(tmp_path: Path, base: dict) -> None:
    snapshot = _with_health(base, {"known": True, "error": None, "publish_seconds": 15, "components": [
        _row("dashboard", "up", device="pc", bot=None, last_seen_age_seconds=5),
        _row("dashboard-push", "up", device="pc", bot=None, last_seen_age_seconds=5)]})
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                      ["mc-plumb", "mc-fix"], [["advance", 180]])
    assert "dashboard on pc" in _text(out["html"]["mc-fix"])
    chip, text = _dashboard_pipe(out["html"]["mc-plumb"])
    assert chip == "down", (chip, text)
    assert "are up" not in text


@needs_node
def test_an_unknown_dashboard_component_does_not_hide_a_down_one(tmp_path: Path, base: dict) -> None:
    snapshot = _with_health(base, {"known": True, "error": None, "components": [
        _row("dashboard", "down", device="pc", bot=None), _row("dashboard-push", "unknown", device="pc", bot=None)]})
    server = _section(render_pages(snapshot)["machine.html"], "mc-plumb")
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                      ["mc-plumb"], [])
    for html in (server, out["html"]["mc-plumb"]):
        row = re.search(r'<span class="mc-m-k">dashboard</span>(<span class="chip[^"]*">[^<]*</span>)', html)
        assert row and row.group(1) == '<span class="chip bad">down</span>', row and row.group(1)


FAULT_SELECTORS = [("unreachable", "box"), ("down", None), ("old-code", None), ("ci-pool", None)]
HANDOFF_BUTTON = "Hand it to the driver"
HANDED_AT = "2026-11-17T12:05:30Z"


def _handoff_snapshot(base: dict) -> dict:
    snapshot = _faulty_machine(base)
    snapshot["health"]["components"].append(_row("waiter", "down", device="mac", reason="no heartbeat"))
    snapshot["slots"]["devices"].append(_device("all", _failed_probe(snapshot["generated_at_epoch"])))
    snapshot["machine_faults"] = [
        {"kind": kind, "device": device, "title": title}
        for (kind, device), title in zip(FAULT_SELECTORS + [("unreachable", "all")], [
            "box is offline", "1 service down", "1 service on older software",
            "CI runner pool: 1 read failing", "all is offline",
        ])
    ]
    snapshot["settings"]["results"] = []
    return snapshot


def _handoff_click(kind: str, device: str | None) -> list:
    return ["click_in", {"panel": "mc-fix", "field": "fault", "fault": kind, "device": device}]


def _handoff_box(html: str, snapshot: dict, kind: str, device: str | None) -> str:
    row = next(r for r in snapshot["machine_faults"] if (r["kind"], r["device"]) == (kind, device))
    pattern = rf'<div class="mc-m-fault"><h3>{re.escape(row["title"])}</h3>.*?</div>'
    match = re.search(pattern, html, flags=re.S)
    assert match, f"missing fault {kind}, {device}"
    return match.group()


def _handoff_row(req_id: str, result: str, error: str | None = None, **extra) -> dict:
    return {"id": req_id, "device": None, "target": "owner", "field": "fault", "result": result,
            "error": error, **extra}


@needs_node
@pytest.mark.parametrize(("kind", "device"), FAULT_SELECTORS)
@pytest.mark.parametrize(("result", "error", "tone"), [
    ("applied", None, "ok"), ("refused", "already-handed", "bad"), ("failed", "driver unavailable", "bad"),
])
def test_fault_handoff_posts_and_shows_result(
    tmp_path: Path, base: dict, kind: str, device: str | None, result: str, error: str | None, tone: str,
) -> None:
    snapshot = _handoff_snapshot(base)
    unrelated = copy.deepcopy(snapshot)
    unrelated["generated_at_epoch"] += 2
    unrelated["settings"]["results"] = [
        _handoff_row("other", "applied"), _handoff_row("mine", "applied", target="restart"),
        _handoff_row("mine", "applied", field="ticket"),
    ]
    later = copy.deepcopy(unrelated)
    later["generated_at_epoch"] += 2
    later["settings"]["results"].append(_handoff_row("mine", result, error))
    click = _handoff_click(kind, device)
    out = _run_machine(tmp_path, snapshot, session=SIGNED_IN, reply={"status": 202, "body": {"id": "mine"}},
                       actions=[click, ["read", "queued"], click, ["poll", unrelated], ["read", "unrelated"],
                                click, ["poll", later]])
    assert [step for step in out["steps"] if "post" in step] == [
        {"post": "/api/settings", "method": "POST", "csrf": "csrf-value",
         "body": {"target": "owner", "op": "fault", "fault": kind, "device": device}},
    ]
    clicks = [step for step in out["steps"] if "clicked" in step]
    assert [step["disabled"] for step in clicks] == [False, True, True]
    for step in [step for step in out["steps"] if "read" in step]:
        assert "Queued — usually applies within a minute." in _handoff_box(step["fix_html"], snapshot, kind, device)
        assert step["fix_html"].count("Queued — usually applies within a minute.") == 1
        assert "Queued — usually applies within a minute." not in step["dev_html"]
    html = out["html"]["mc-fix"]
    text = "Saved" if result == "applied" else f"Could not apply: {error}"
    assert f'<span class="mc-m-out {tone}" role="status">{text}</span>' in _handoff_box(html, snapshot, kind, device)
    assert text not in out["html"]["mc-devices"]
    assert html.count(f'>{text}</span>') == 1


@needs_node
def test_fault_handoff_is_scoped_and_requires_sign_in(tmp_path: Path, base: dict) -> None:
    snapshot = _handoff_snapshot(base)
    snapshot["machine_faults"] = [r for r in snapshot["machine_faults"] if r["kind"] != "old-code"]
    click = _handoff_click("unreachable", "box")
    for session in (None, {"signed_in": False}):
        out = _run_machine(tmp_path / str(session is None), snapshot, session=session,
                           reply={"status": 202, "body": {"id": "never"}}, actions=[click])
        assert not [step for step in out["steps"] if "post" in step]
        assert next(step for step in out["steps"] if "clicked" in step)["disabled"]
        if session is None:
            assert out["html"]["mc-fix"] == _page_fix(snapshot)
    out = _run_machine(tmp_path / "in", snapshot, session=SIGNED_IN,
                       reply=[{"status": 403, "body": {"error": "not-approver"}},
                              {"status": 202, "body": {"id": "box"}},
                              {"status": 202, "body": {"id": "all"}},
                              {"status": 202, "body": {"id": "disable"}}],
                       actions=[click, ["read", "refused"], click, _handoff_click("unreachable", "all"),
                                ["click_in", {"panel": "mc-fix", "device": "box", "field": "enabled"}]])
    posts = [step["body"] for step in out["steps"] if "post" in step]
    assert posts == [
        {"target": "owner", "op": "fault", "fault": "unreachable", "device": "box"},
        {"target": "owner", "op": "fault", "fault": "unreachable", "device": "box"},
        {"target": "owner", "op": "fault", "fault": "unreachable", "device": "all"},
        {"device": "box", "field": "enabled", "expect": True, "value": False},
    ]
    refused = next(step for step in out["steps"] if step.get("read") == "refused")
    err_msg = "Only the factory approver can change device settings."
    assert err_msg in _handoff_box(refused["fix_html"], snapshot, "unreachable", "box")
    assert err_msg not in _handoff_box(refused["fix_html"], snapshot, "unreachable", "all")
    assert err_msg not in refused["dev_html"]
    html = out["html"]["mc-fix"]
    assert "1 service on older software" in html
    assert html.count(HANDOFF_BUTTON) == len(snapshot["machine_faults"])
    assert 'data-fault="old-code"' not in html
    assert [step["disabled"] for step in out["steps"] if "clicked" in step] == [False] * 4


@needs_node
@pytest.mark.parametrize(("result", "error"), [("applied", None), ("refused", "already-handed")])
def test_open_fault_handoff_hides_button_until_closed(tmp_path: Path, base: dict, result: str, error: str | None) -> None:
    snapshot = _handoff_snapshot(base)
    opened = copy.deepcopy(snapshot)
    opened["generated_at_epoch"] += 2
    opened["machine_faults"][0]["handed_at"] = HANDED_AT
    opened["settings"]["results"] = [_handoff_row("mine", result, error)]
    without_audit = copy.deepcopy(opened)
    del without_audit["settings"]["results"]
    server = _page_fix(without_audit)
    assert _run_machine(tmp_path / "readonly", without_audit)["html"]["mc-fix"] == server
    reloaded = _run_machine(tmp_path / "reload", without_audit, session=SIGNED_IN)["html"]["mc-fix"]
    assert HANDOFF_BUTTON not in _handoff_box(reloaded, snapshot, "unreachable", "box")
    box = _handoff_box(server, snapshot, "unreachable", "box")
    assert f"Driver has it since {HANDED_AT}" in box and HANDOFF_BUTTON not in box
    assert 'Turn off box' in box
    assert HANDOFF_BUTTON in _handoff_box(server, snapshot, "unreachable", "all")
    closed = copy.deepcopy(snapshot)
    closed["generated_at_epoch"] += 4
    closed["settings"]["results"] = opened["settings"]["results"]
    click = _handoff_click("unreachable", "box")
    out = _run_machine(tmp_path / "live", snapshot, session=SIGNED_IN,
                       reply={"status": 202, "body": {"id": "mine"}},
                       actions=[click, ["read", "queued"], ["poll", opened], ["read", "open"], ["poll", closed]])
    queued = next(step for step in out["steps"] if step.get("read") == "queued")
    assert "Queued — usually applies within a minute." in _handoff_box(queued["fix_html"], snapshot, "unreachable", "box")
    live = next(step for step in out["steps"] if step.get("read") == "open")
    box = _handoff_box(live["fix_html"], snapshot, "unreachable", "box")
    assert f"Driver has it since {HANDED_AT}" in box and HANDOFF_BUTTON not in box
    expected_msg = "Saved" if result == "applied" else f"Could not apply: {error}"
    assert f'>{expected_msg}</span>' in box
    assert HANDOFF_BUTTON in _handoff_box(live["fix_html"], snapshot, "unreachable", "all")
    box = _handoff_box(out["html"]["mc-fix"], snapshot, "unreachable", "box")
    assert HANDOFF_BUTTON in box and "Driver has it since" not in box


@needs_node
def test_fault_handoff_audit_can_arrive_before_post_response(tmp_path: Path, base: dict) -> None:
    snapshot = _handoff_snapshot(base)
    opened = copy.deepcopy(snapshot)
    opened["generated_at_epoch"] += 2
    opened["machine_faults"][0]["handed_at"] = HANDED_AT
    opened["settings"]["results"] = [_handoff_row("mine", "applied")]
    click = _handoff_click("unreachable", "box")
    out = _run_machine(tmp_path, snapshot, session=SIGNED_IN,
                       reply={"status": 202, "body": {"id": "mine"}, "defer": True},
                       actions=[click, ["read", "sending"], click, ["poll", opened], ["settle_settings", None]])
    assert [step["disabled"] for step in out["steps"] if "clicked" in step] == [False, True]
    assert len([step for step in out["steps"] if "post" in step]) == 1
    sending = next(step for step in out["steps"] if step.get("read") == "sending")
    assert "Sending request…" in _handoff_box(sending["fix_html"], snapshot, "unreachable", "box")
    box = _handoff_box(out["html"]["mc-fix"], snapshot, "unreachable", "box")
    assert f"Driver has it since {HANDED_AT}" in box
    assert '<span class="mc-m-out ok" role="status">Saved</span>' in box
    assert HANDOFF_BUTTON not in box


@needs_node
def test_fault_handoff_network_error_retries_and_sign_out_ignores_late_response(tmp_path: Path, base: dict) -> None:
    snapshot = _handoff_snapshot(base)
    click = _handoff_click("down", None)
    out = _run_machine(tmp_path, snapshot, session=SIGNED_IN,
                       reply=[{"network": True}, {"status": 202, "body": {"id": "mine"}, "defer": True}],
                       actions=[click, ["read", "network"], click, ["sign_out", None], ["read", "signed-out"],
                                ["settle_settings", None], click])
    assert [step["disabled"] for step in out["steps"] if "clicked" in step] == [False, False, True]
    assert len([step for step in out["steps"] if "post" in step]) == 2
    network = next(step for step in out["steps"] if step.get("read") == "network")
    assert '<span class="mc-m-out bad" role="status">Could not reach the dashboard server.</span>' in _handoff_box(
        network["fix_html"], snapshot, "down", None)
    signed_out = next(step for step in out["steps"] if step.get("read") == "signed-out")
    assert signed_out["fix_html"] == out["html"]["mc-fix"] == _page_fix(snapshot)


@needs_node
@pytest.mark.parametrize(("change", "names"), [
    ({}, ["pc"]),
    ({"held": 1}, ["pc", "box2"]),
    ({"running": True}, ["pc", "box2"]),
    ({"enabled": True}, ["pc", "box2"]),
], ids=["idle", "held", "running", "re-enabled"])
def test_a_disabled_device_is_folded_away_unless_it_holds_work(
    tmp_path: Path, base: dict, change: dict, names: list[str],
) -> None:
    box2 = {**_device("box2", None, enabled=False), "drain": True, **{k: v for k, v in change.items() if k != "running"}}
    snapshot = _with_devices(base, [_device("pc", None), _device("box", None, enabled=False), box2], [])
    job = {**base["running"][0], "recipient": "claude"}
    snapshot["running"] = [dict(job, device="box", recipient="qa"), dict(job, device="box", venue="cloud")]
    if change.get("running"):
        snapshot["running"].append(dict(job, device="box2"))
    server = _page_devices(snapshot)
    assert _run_machine(tmp_path, snapshot)["html"]["mc-devices"] == server
    shown, off = server.split('<details class="mc-m-trouble mc-m-off">')
    assert re.findall(r'<article class="[^"]*" data-device="([^"]+)">', shown) == names
    assert re.findall(r'<article class="[^"]*" data-device="([^"]+)">', off) == [
        name for name in ("box", "box2") if name not in names]
    active = 1 + bool(change.get("enabled"))
    assert f'{active} active device{"s" if active > 1 else ""} of {len(names)} ·' in server
    if len(names) == 2 and not change.get("enabled"):
        assert ">Turn on</button>" in _card(server, "box2")


@needs_node
def test_an_idle_worker_turned_off_here_can_be_turned_back_on(tmp_path: Path, base: dict) -> None:
    snapshot = _with_devices(base, [_device("pc", None), _device("mac", None)], [])
    snapshot["running"] = []

    def poll(ident: str, enabled: bool, after: int) -> dict:
        later = copy.deepcopy(snapshot)
        later["generated_at_epoch"] += after
        later["slots"]["devices"][1]["enabled"] = enabled
        later["settings"] = {"results": [{
            "id": ident, "device": "mac", "field": "enabled", "previous": not enabled, "new": enabled,
            "result": "applied", "error": None, "applied_at": "2026-11-17T12:00:00Z", "target": None, "account": None,
        }]}
        return later

    off_poll, on_poll = poll("req-off", False, 2), poll("req-on", True, 4)
    power = ["click_in", {"panel": "mc-devices", "device": "mac", "field": "enabled"}]
    out = _run_machine(
        tmp_path, snapshot, session=SIGNED_IN,
        reply=[{"status": 202, "body": {"id": "req-off"}}, {"status": 202, "body": {"id": "req-on"}}],
        actions=[power, ["poll", off_poll], ["read", "off"], power, ["poll", on_poll]],
    )
    assert [step["body"] for step in out["steps"] if "post" in step] == [
        {"device": "mac", "field": "enabled", "expect": True, "value": False},
        {"device": "mac", "field": "enabled", "expect": False, "value": True},
    ]
    off = next(step for step in out["steps"] if step.get("read") == "off")["dev_html"]
    for page in (off, _page_devices(off_poll)):
        shown, folded = page.split('<details class="mc-m-trouble mc-m-off">')
        assert folded.startswith("<summary>Turned off (1)</summary>")
        assert 'data-device="mac"' not in shown and ">Turn on</button>" in _card(folded, "mac")
    assert "mc-m-off" not in out["html"]["mc-devices"]
    assert ">Turn off</button>" in _card(out["html"]["mc-devices"], "mac")


@needs_node
def test_the_turned_off_list_stays_open_across_polls(tmp_path: Path, base: dict) -> None:
    snapshot = _with_devices(base, [_device("pc", None), _device("box", None, enabled=False)], [])
    snapshot["running"] = []
    later = {**snapshot, "generated_at_epoch": snapshot["generated_at_epoch"] + 2}
    out = _run_machine(tmp_path, snapshot, actions=[["open_off", None], ["poll", later]])
    assert '<details class="mc-m-trouble mc-m-off" open="">' in out["html"]["mc-devices"]


@needs_node
def test_only_turned_off_devices_is_not_an_empty_machines_file(tmp_path: Path, base: dict) -> None:
    snapshot = _with_devices(base, [_device("box", None, enabled=False)], [])
    snapshot["running"] = []
    server = _page_devices(snapshot)
    assert _run_machine(tmp_path, snapshot)["html"]["mc-devices"] == server
    assert "no devices: machines.yml" not in server
    assert "<summary>Turned off (1)</summary>" in server
