"""The Machine page frame and its Needs fixing panel (#2458)."""

from __future__ import annotations

import copy
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from lib import health
from lib.dashboard import collect_snapshot, render_pages, render_static_assets
from lib.dashboard_pages import machine, mc_shell
from tests.pool_helpers import TARGET_MACHINES_YML
from tests.test_dashboard import NOW, make_db
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_layout import _no_script, _snapshot, needs_node, run_harness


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


def test_down_components_are_listed_with_their_reasons(base: dict) -> None:
    inner = _page_fix(_with_health(base, CASES["down"]))
    heading = re.match(r"<h2>(.*?)</h2>", inner).group(1)
    assert _text(heading) == "Needs fixing2"
    assert re.search(r'<span class="count bad">2</span>', heading)
    body = _body(inner)
    assert "2 components down" in _text(body)
    facts = re.findall(r"<li>(.*?)</li>", body, flags=re.S)
    assert [re.findall(r">([^<]+)<", fact) for fact in facts] == [
        ["waiter · claude-bot on mac", "no heartbeat for 12m"],
        ["relay · claude-bot on mini", "never seen"],
    ]
    assert "spare" not in inner and "poller" not in inner and "retired" not in inner


def test_one_down_component_reads_singular(base: dict) -> None:
    inner = _page_fix(_with_health(base, {"known": True, "components": DOWN[:1]}))
    assert "1 component down" in _text(inner)
    assert "1 components" not in _text(inner)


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
        ["box cannot be reached", "2 slots out of the pool",
         "Last try 40s ago", "tried every 1m 00s",
         "Answered", "exited 124: timed out",
         "Last answered", "2h 00m ago"],
        ["1 component down", "waiter · claude-bot on mac", "no heartbeat for 12m"],
    ]
    assert '<p class="mc-m-chips"><span class="chip bad">2 slots out of the pool</span></p>' in inner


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
    assert [fault[:3] for fault in _faults(inner)] == [["box cannot be reached", "2 components down",
                                                        "1 slot out of the pool"]]
    assert "waiter" not in inner and "relay" not in inner


def test_a_device_that_never_answered_says_so(base: dict) -> None:
    now = base["generated_at_epoch"]
    snapshot = _with_devices(base, [_device("box", _failed_probe(now, error=None, answered_ago=None),
                                            enabled=False)], [])
    assert _faults(_page_fix(snapshot)) == [[
        "box cannot be reached",
        "Last try 40s ago", "interval unknown",
        "Answered", "no answer recorded",
        "Last answered", "never",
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
        "4 components on old code",
        "Checkout", "abc1234",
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
        "box cannot be reached", "1 component down", "1 component on old code"]
    assert _faults(inner)[2] == ["1 component on old code", "Checkout", "abc1234",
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
        "1 component down", "1 component on old code", "CI runner pool: 1 read failing"]


def test_machine_frame_has_its_heading_and_sub_nav(base: dict) -> None:
    html = render_pages(base)["machine.html"]
    assert '<h1 class="mc-m-title">Machine</h1>' in html
    nav = re.search(r'<nav class="mc-m-sub" aria-label="Machine">(.*?)</nav>', html, flags=re.S).group(1)
    assert re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>', nav) == [
        ("machine.html", ' aria-current="page"', "Health and devices"),
        ("accounts.html", "", "Accounts"),
        ("accounts.html#routing", "", "Routing"),
        ("accounts.html#rules", "", "Rules"),
    ]
    assert "This screen is not built yet." not in html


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
    assert "2 components down" in _text(_script_fix(tmp_path / "before", down))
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
    assert "box cannot be reached" in _text(_script_fix(tmp_path / "before", out))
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
    assert _faults(inner)[0][0] == "mac cannot be reached"
    assert "box cannot be reached" not in inner
    assert "device-probe on box" in inner
    assert "Last try 40s ago" in inner and "tried every 1m 00s" in inner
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
    assert [tag for tag, _, _ in parser.children] == ["h1", "nav", "section"]
    for tag, ident, classes in parser.children:
        assert _grid_column(css, tag, ident, classes) == "1/-1", (tag, ident, sorted(classes))
