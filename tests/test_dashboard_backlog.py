"""The Backlog gate model (#2442): one gate per blocker, Then, and who can clear it (SPEC section 7)."""

from __future__ import annotations

import copy
import html
import json
import re
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import _blocked_by, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_page import PAGES, render_page
from lib.dashboard_pages import backlog
from lib.dashboard_pages.ticket_detail import resolve_ticket, ticket_view
from lib.feeder_gates import GateLines, Progress, Ref, RefStatus, blocker_waits, github_ref, linear_status
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_layout import _snapshot, run_harness
from tests.test_dashboard_pixelstrip import _node, needs_node
from tests.test_dashboard_static import _serve
from tests.test_dashboard_tickets2 import _css_selectors

PACK = Path(__file__).parent / "fixtures" / "dashboard_backlog" / "status.json"
C = "maxharris1/cleffy"


@pytest.fixture
def pack() -> dict:
    return json.loads(PACK.read_text())


def _issues(items) -> list[str]:
    return [item["issue"] for item in items]


def _by_ref(snapshot: dict) -> dict[str | None, backlog.Gate]:
    gates = backlog.gates(snapshot)
    by_ref = {gate.blocker["ref"] if gate.blocker else None: gate for gate in gates}
    assert len(by_ref) == len(gates), "one gate per blocker"
    return by_ref


def test_the_pack_holds_what_the_snapshot_writes(pack: dict) -> None:
    for item in pack["feeder"]["items"]:
        if "blocked_by" in item:
            assert item["blocked_by"] == _blocked_by(item["reason"], item["repo"]), item["issue"]


@pytest.mark.parametrize(
    ("repo", "ticket_id", "key"),
    [
        ("Maxharris1/Cleffy", "12", "maxharris1/cleffy#12"),
        ("aut0-code/aut0", "AUT-12", "AUT-12"),
        ("o/r", "aut-12", "o/r#aut-12"),
    ],
)
def test_ticket_keys(repo: str, ticket_id: str, key: str) -> None:
    assert backlog.ticket_key(repo, ticket_id) == key


def test_each_waiting_item_sits_under_every_blocker_it_names(pack: dict) -> None:
    gates = _by_ref(pack)
    assert {ref: _issues(gate.starts) for ref, gate in gates.items()} == {
        f"{C}#50": ["101", "102"],
        f"{C}#52": ["101"],
        f"{C}#54": ["103"],
        f"{C}#101": ["104"],
        f"{C}#70": ["105"],
        f"{C}#71": ["106"],
        "other/untracked#5": ["107"],
        None: ["108"],
        f"{C}#51": ["109"],
        f"{C}#53": ["110"],
        f"{C}#102": ["111"],
        "AUT-9": ["AUT-20"],
        "AUT-11": ["AUT-21"],
        "AUT-20": ["AUT-22"],
    }
    waiting = [item for item in pack["feeder"]["items"] if item["state"] == "waiting-blocked"]
    for item in waiting:
        refs = [entry["ref"] for entry in item["blocked_by"]] or [None]
        assert [ref for ref, gate in gates.items() if item in gate.starts] == sorted(
            refs, key=list(gates).index
        ), item["issue"]


def test_gates_sort_by_how_many_they_release(pack: dict) -> None:
    gates = backlog.gates(pack)
    assert gates[0].blocker["ref"] == f"{C}#50"
    sizes = [len(gate.starts) for gate in gates]
    assert sizes == sorted(sizes, reverse=True)


def test_a_file_blocker_names_its_path(pack: dict) -> None:
    gate = _by_ref(pack)[f"{C}#54"]
    assert gate.blocker == {"kind": "file", "ref": f"{C}#54", "path": "lib/x.py", "note": None}


def test_capacity_and_fed_items_hold_no_gate(pack: dict) -> None:
    started = {issue for gate in backlog.gates(pack) for issue in _issues(gate.starts)}
    assert not started & {"120", "130", "50"}


def test_then_lists_only_tickets_waiting_on_the_rows_own_starts(pack: dict) -> None:
    gates = _by_ref(pack)
    assert {ref: _issues(gate.then) for ref, gate in gates.items() if gate.then} == {
        f"{C}#50": ["104", "111"],
        f"{C}#52": ["104"],
        "AUT-9": ["AUT-22"],
    }


def test_then_leaves_out_the_rows_own_starts(pack: dict) -> None:
    snapshot = copy.deepcopy(pack)
    items = snapshot["feeder"]["items"]
    second = next(item for item in items if item["issue"] == "102")
    second["reason"] = "waiting on #50, #101"
    second["blocked_by"] = _blocked_by(second["reason"], C)
    gate = _by_ref(snapshot)[f"{C}#50"]
    assert _issues(gate.starts) == ["101", "102"]
    assert _issues(gate.then) == ["104", "111"]


WHO = {
    f"{C}#50": ("you", "you", None, "inbox.html", None),
    f"{C}#51": ("driver", "the driver", None, None, None),
    f"{C}#52": ("bot", "codex working on it", None, None, "codex"),
    f"{C}#53": ("factory", "the factory", "review", None, None),
    f"{C}#54": ("holder", f"{C}#54", "lib/x.py", None, None),
    f"{C}#101": ("factory", "the factory", "its own gate", None, None),
    f"{C}#102": ("factory", "the factory", "its own gate", None, None),
    "AUT-20": ("factory", "the factory", "its own gate", None, None),
    f"{C}#70": ("nobody", "nobody yet", None, None, None),
    "AUT-9": ("nobody", "nobody yet", None, None, None),
    f"{C}#71": ("unknown", "unknown", None, None, None),
    "AUT-11": ("unknown", "unknown", None, None, None),
    "other/untracked#5": ("unknown", "unknown", None, None, None),
    None: ("unknown", "unknown", None, None, None),
}


def test_who_can_clear_follows_spec_section_7(pack: dict) -> None:
    gates = _by_ref(pack)
    assert {ref: tuple(gate.who) for ref, gate in gates.items()} == WHO


def _blocking(snapshot: dict, reason: str) -> backlog.Who:
    snapshot = copy.deepcopy(snapshot)
    item = {"repo": C, "issue": "199", "title": "t", "state": "waiting-blocked", "pr": None, "reason": reason,
            "blocked_by": _blocked_by(reason, C), "fed_age_seconds": None, "tier": None, "own_tier": None}
    snapshot["feeder"]["items"] = [item]
    (gate,) = backlog.gates(snapshot)
    return gate.who


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        ("waiting on #50 (status unreadable)", "unknown"),
        ("waiting on #50 (not found)", "unknown"),
        ("waiting on file lib/x.py held by #50", "holder"),
        ("waiting on #50 (closed as not planned)", "you"),
    ],
)
def test_the_first_matching_resolver_wins(pack: dict, reason: str, kind: str) -> None:
    pack["running"].append(dict(pack["running"][0], ticket_id="60", source="#50", recipient="claude"))
    pack["attention"]["items"].append(dict(pack["attention"]["items"][0], ticket_id="60", source="#50"))
    assert _blocking(pack, reason).kind == kind


@pytest.mark.parametrize(
    ("drop", "kind"),
    [((), "you"), (("you",), "driver"), (("you", "driver"), "bot"), (("you", "driver", "bot"), "factory"),
     (("you", "driver", "bot", "factory"), "nobody")],
)
def test_each_resolver_yields_to_the_one_above(pack: dict, drop: tuple[str, ...], kind: str) -> None:
    ticket = {"repo": C, "ticket_id": "77", "source": "#77", "pr": "77", "title": None, "tracker": "github"}
    pack["tickets"] = [] if "factory" in drop else [dict(ticket, state="review" if "you" in drop else "waiting-max")]
    pack["attention"]["items"] = [] if "driver" in drop else [dict(ticket, kind="needs-attention", detail="ci-stale")]
    pack["running"] = [] if "bot" in drop else [dict(ticket, job="j", action="fix", recipient="claude")]
    assert _blocking(pack, "waiting on #77").kind == kind


@pytest.mark.parametrize("blocker", ["#77", "#88"])
def test_a_ticket_row_is_matched_by_its_source_issue_and_its_pr(pack: dict, blocker: str) -> None:
    ticket = {"repo": C, "ticket_id": "88", "source": "#77", "pr": "88", "title": None, "tracker": "github"}
    pack["tickets"] = [dict(ticket, state="building")]
    pack["running"] = [dict(ticket, job="j", action="fix", recipient="codex")]
    assert tuple(_blocking(pack, f"waiting on {blocker}")) == ("bot", "codex working on it", None, None, "codex")
    pack["running"] = []
    pack["tickets"] = [dict(ticket, state="waiting-max")]
    assert _blocking(pack, f"waiting on {blocker}").kind == "you"


def test_a_ticket_named_twice_by_one_item_starts_once() -> None:
    item = {"repo": C, "issue": "2", "state": "waiting-blocked",
            "blocked_by": _blocked_by(f"waiting on #1, {C.upper()}#1", C)}
    (gate,) = backlog.gates({"feeder": {"items": [item]}})
    assert _issues(gate.starts) == ["2"]


@pytest.mark.parametrize("first", ["20", "30"])
def test_an_unreadable_blocker_is_unknown_whichever_item_comes_first(pack: dict, first: str) -> None:
    reasons = {"20": "waiting on a blocker cycle: #20 -> #10 -> #20", "30": "waiting on #10 (status unreadable)"}
    order = [first, *(issue for issue in reasons if issue != first)]
    items = [{"repo": C, "issue": issue, "state": "waiting-blocked", "blocked_by": _blocked_by(reasons[issue], C)}
             for issue in order]
    (gate,) = backlog.gates({**pack, "feeder": {"items": items}})
    assert gate.who.kind == "unknown"


def test_the_driver_owns_every_flag_past_the_inbox_cap(pack: dict) -> None:
    pack["driver_inbox"] = []
    pack["attention"]["items"].append({"kind": "needs-attention", "repo": C, "ticket_id": "77", "detail": "ci-stale"})
    assert _blocking(pack, "waiting on #77").kind == "driver"


def test_an_item_without_blocked_by_names_no_blocker() -> None:
    snapshot = {"feeder": {"items": [{"repo": C, "issue": 8, "state": "waiting-blocked"}]},
                "tickets": [{"repo": C, "ticket_id": 8, "pr": 55, "state": "building"}]}
    (gate,) = backlog.gates(snapshot)
    assert (gate.key, gate.blocker, _issues(gate.starts)) == ("", None, ["8"])
    assert '<li class="gate" data-gate="none">' in backlog.backlog_main(snapshot)


def test_a_snapshot_without_feeder_items_has_no_gates(pack: dict) -> None:
    assert backlog.gates({**pack, "feeder": None}) == []


def _rows(page: str) -> dict[str, dict[str, str]]:
    rows = re.findall(r'<li class="gate" data-gate="([^"]*)">(.*?)</li>', page, flags=re.S)
    return {html.unescape(key): dict(re.findall(r'<div class="gate-(\w+)">(.*?)</div>', row, flags=re.S))
            for key, row in rows}


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


WHO_CELL = {
    f"{C}#50": ("you", "you", "static", "#ff9e64", "inbox.html"),
    f"{C}#51": ("the driver", "muted", "static", "#8b93b8", None),
    f"{C}#52": ("codex working on it", "bot", "field", "codex", None),
    f"{C}#53": ("the factory · review", "muted", "static", "#8b93b8", None),
    f"{C}#54 lib/x.py": ("cleffy#54 · lib/x.py", "muted", "static", "#8b93b8", None),
    f"{C}#101": ("the factory · its own gate", "muted", "static", "#8b93b8", None),
    f"{C}#102": ("the factory · its own gate", "muted", "static", "#8b93b8", None),
    "AUT-20": ("the factory · its own gate", "muted", "static", "#8b93b8", None),
    f"{C}#70": ("nobody yet", "nobody", "static", "#f7768e", None),
    "AUT-9": ("nobody yet", "nobody", "static", "#f7768e", None),
    f"{C}#71": ("unknown", "muted", "static", "#8b93b8", None),
    "AUT-11": ("unknown", "muted", "static", "#8b93b8", None),
    "other/untracked#5": ("unknown", "muted", "static", "#8b93b8", None),
    "none": ("unknown", "muted", "static", "#8b93b8", None),
}


def test_the_who_cell_follows_spec_section_7(pack: dict) -> None:
    rows = _rows(backlog.backlog_main(pack))
    found = {}
    for key, cells in rows.items():
        who = cells["who"]
        (tone, text), = re.findall(r'<span class="who-(\w+)">(.*?)</span>', who, flags=re.S)
        (px, tint), = re.findall(
            rf'<canvas class="px" data-px="(\w+)" data-tint="([^"]+)"[^>]*data-px-key="gate-{re.escape(key)}"', who)
        links = re.findall(r'<a href="([^"]+)">Decide it →</a>', who)
        assert len(re.findall(r"<a ", who)) == len(links), key
        found[key] = (_text(text), tone, px, tint, links[0] if links else None)
    assert found == WHO_CELL


WAY = {
    f"{C}#50": ("cleffy#50", "ticket.html#t=maxharris1%2Fcleffy%2360"),
    f"{C}#54 lib/x.py": ("lib/x.py a file another ticket is changing", None),
    f"{C}#71": ("cleffy#71 status unreadable", "ticket.html#t=maxharris1%2Fcleffy%2371"),
    "AUT-11": ("AUT-11 not found", None),
    "AUT-9": ("AUT-9", None),
    "other/untracked#5": ("untracked#5", "ticket.html#t=other%2Funtracked%235"),
    "none": ("no blocker named", None),
}

STARTS = {
    f"{C}#50": (["cleffy#101", "#102"], ["cleffy#104", "#111"]),
    "none": (["cleffy#108"], []),
    "AUT-11": (["AUT-21"], []),
    "AUT-20": (["AUT-22"], []),
    "AUT-9": (["AUT-20"], ["AUT-22"]),
    f"{C}#101": (["cleffy#104"], []),
    f"{C}#102": (["cleffy#111"], []),
    f"{C}#51": (["cleffy#109"], []),
    f"{C}#52": (["cleffy#101"], ["cleffy#104"]),
    f"{C}#53": (["cleffy#110"], []),
    f"{C}#54 lib/x.py": (["cleffy#103"], []),
    f"{C}#70": (["cleffy#105"], []),
    f"{C}#71": (["cleffy#106"], []),
    "other/untracked#5": (["cleffy#107"], []),
}


def test_every_gate_renders(pack: dict) -> None:
    gates = backlog.gates(pack)
    rows = _rows(backlog.backlog_main(pack))
    assert list(rows) == [backlog.gate_id(gate) for gate in gates]
    assert len(rows) == len(gates) == 14
    for gate in gates:
        cells = rows[backlog.gate_id(gate)]
        count = re.search(r'<b class="gate-n">(\d+)</b>', cells["starts"]).group(1)
        chips = [_text(chip) for chip in re.findall(r'<span class="tk">(.*?)</span>', cells["starts"])]
        assert (int(count), chips, _text(cells["then"]).split()) == (
            len(gate.starts), *STARTS[backlog.gate_id(gate)]), gate.key
    for key, (text, href) in WAY.items():
        way = rows[key]["way"]
        assert _text(way) == text, key
        assert re.findall(r'href="([^"]+)"', way) == ([href] if href else []), key


def test_the_backlog_page_writes_nothing(pack: dict) -> None:
    page = backlog.backlog_main(pack)
    for tag in ("<form", "<button", "<input", "<select", "<textarea"):
        assert tag not in page, tag
    hrefs = re.findall(r'href="([^"]*)"', page)
    assert hrefs
    for href in hrefs:
        assert href in ("tickets.html", "inbox.html") or href.startswith("ticket.html#t="), href


SAMPLES = (
    "cleffy#285", "cleffy#310", "cleffy#347", "AUT-2298", "AUT-800", "AUT-2237", "AUT-2300", "factory#796",
    "factory#782", "197", "73", "2d 4h", "QA worker super", "both are in your inbox", "Decide them",
    "Label it ready", "Label them ready", "Run this next", "Open in Linear", "Show all gates", "57 more tickets",
)


@pytest.mark.parametrize("feeder", ["pack", "none"])
def test_no_backlog_sample_or_placeholder_is_rendered(pack: dict, feeder: str) -> None:
    text = _text(backlog.backlog_main(pack if feeder == "pack" else {**pack, "feeder": None}))
    assert not re.search(r"\[[^\]]*\]", text)
    assert not re.search(r"\bNEW\b", text)
    assert "not built yet" not in text
    for sample in SAMPLES:
        assert not re.search(rf"\b{re.escape(sample)}\b", text), sample


def test_a_backlog_with_no_gates_says_so(pack: dict) -> None:
    page = backlog.backlog_main({**pack, "feeder": None})
    assert "Nothing is waiting behind a gate." in _text(page)
    assert '<li class="gate"' not in page
    assert "Starts when it clears" not in page
    assert "<h1>Backlog</h1>" in page and '<div id="backlog">' in page


def _waits(blocker: Ref, status: RefStatus) -> str:
    ref = github_ref(C, 199)
    return blocker_waits({ref: GateLines(blocked_by=frozenset({blocker}))}, {blocker: status})[ref].reason


@pytest.mark.parametrize(
    ("blocker", "status"),
    [
        (github_ref(C, 70), RefStatus(Progress.UNFINISHED, detail="closed as not planned")),
        (github_ref(C, 70), RefStatus(Progress.UNFINISHED)),
        (github_ref(C, 70), RefStatus(Progress.MISSING)),
        (Ref("linear", "aut0-code/aut0", "AUT-9"), linear_status("canceled")),
    ],
)
def test_only_an_open_blocker_is_nobody_yet(pack: dict, blocker: Ref, status: RefStatus) -> None:
    reason = _waits(blocker, status)
    assert _blocking(pack, reason).kind == "unknown", reason
    open_reason = _waits(blocker, RefStatus(Progress.OPEN))
    assert _blocking(pack, open_reason).kind == "nobody", open_reason


@pytest.mark.parametrize("first", ["20", "30"])
def test_a_blocker_one_item_reads_as_closed_is_not_nobody_yet(pack: dict, first: str) -> None:
    reasons = {"20": "waiting on #70", "30": "waiting on #70 (closed as not planned)"}
    order = [first, *(issue for issue in reasons if issue != first)]
    items = [{"repo": C, "issue": issue, "state": "waiting-blocked", "blocked_by": _blocked_by(reasons[issue], C)}
             for issue in order]
    snapshot = {**pack, "feeder": {"items": items}}
    (gate,) = backlog.gates(snapshot)
    assert gate.who.kind == "unknown"
    assert "nobody yet" not in _text(_rows(backlog.backlog_main(snapshot))[f"{C}#70"]["who"])


def _px_keys(page: str) -> list[str]:
    return re.findall(r'data-px-key="([^"]*)"', page)


def _holder_and_bot(pack: dict) -> dict:
    reasons = {"140": "waiting on file lib/x.py held by #52", "141": "waiting on #52",
               "142": "waiting on file lib/y.py held by #52"}
    pack["feeder"]["items"] += [
        {"repo": C, "issue": issue, "state": "waiting-blocked", "blocked_by": _blocked_by(reason, C)}
        for issue, reason in reasons.items()
    ]
    return pack


def test_every_gate_row_has_its_own_strip_and_key(pack: dict) -> None:
    page = backlog.backlog_main(_holder_and_bot(pack))
    rows = re.findall(r'<li class="gate" data-gate="([^"]*)">', page)
    keys = _px_keys(page)
    assert len(rows) == len(set(rows)) == len(backlog.gates(pack))
    assert len(keys) == len(set(keys)) == len(rows) + len(backlog.LEGEND)
    whos = {html.unescape(key): cells["who"] for key, cells in _rows(page).items()}
    assert 'data-px="field" data-tint="codex"' in whos[f"{C}#52"]
    assert "cleffy#52 · lib/x.py" in _text(whos[f"{C}#52 lib/x.py"])
    assert "cleffy#52 · lib/y.py" in _text(whos[f"{C}#52 lib/y.py"])


@needs_node
def test_every_strip_draws_and_a_bot_strip_beside_a_holder_of_its_ticket_moves(pack: dict, tmp_path: Path) -> None:
    page = backlog.backlog_main(_holder_and_bot(pack))
    canvases = [dict(re.findall(r'([\w-]+)="([^"]*)"', canvas)) for canvas in re.findall(r"<canvas [^>]*>", page)]
    bot = next(i for i, attrs in enumerate(canvases) if attrs.get("data-tint") == "codex")
    out = _node(tmp_path, "const attrs = " + json.dumps(canvases) + r""";
      found = attrs.map(a => canvas(a, 160, 8)); PX.bind(); out.bind = found.map(draws);
      frame(2000); out.frame = found.map(draws);
    """)
    assert all(draws >= 1 for draws in out["bind"]), out["bind"]
    assert out["frame"][bot] > out["bind"][bot]


@pytest.mark.parametrize(("blocker", "address"), [("#50", f"{C}#60"), ("#60", f"{C}#60"), ("#52", f"{C}#52")])
def test_a_tracked_blocker_links_its_ticket(pack: dict, blocker: str, address: str) -> None:
    pack["feeder"]["items"] = [{"repo": C, "issue": "199", "state": "waiting-blocked",
                                "blocked_by": _blocked_by(f"waiting on {blocker}", C)}]
    (row,) = _rows(backlog.backlog_main(pack)).values()
    (href,) = re.findall(r'href="([^"]+)"', row["way"])
    assert urllib.parse.unquote(href.removeprefix("ticket.html#t=")) == address
    assert _text(row["way"]) == f"cleffy{blocker}"
    records = {row["repo"] + "#" + row["ticket_id"]: dict(row) for row in pack["tickets"]}
    snapshot = {**pack, "queued": []}
    assert resolve_ticket(snapshot, address, records)["address"] == address


def test_every_backlog_css_selector_is_scoped_under_backlog() -> None:
    selectors = _css_selectors(backlog.CSS)
    assert selectors
    assert all(re.match(r"#backlog\b", selector) for selector in selectors), selectors


def test_backlog_css_loads_nothing() -> None:
    assert not [token for token in ("url(", "@import", "http", "data:", "//") if token in backlog.CSS]


def test_the_pack_renders_every_page(pack: dict, tmp_path: Path) -> None:
    pages = render_pages({**_snapshot(tmp_path), **pack})
    assert set(pages) >= set(PAGES)
    assert pages["backlog.html"].count('<li class="gate"') == 14


def test_the_pack_rows_carry_every_collected_key(pack: dict, tmp_path: Path) -> None:
    seeded = _snapshot(tmp_path)
    for table in ("tickets", "running"):
        always = set.intersection(*(set(row) for row in seeded[table]))
        sometimes = set.union(*(set(row) for row in seeded[table]))
        for row in pack[table]:
            assert always <= set(row) <= sometimes, (table, always - set(row), set(row) - sometimes)
    assert set(pack["feeder"]) == {"eligible", "fed", "waiting_capacity", "waiting_blocked", "items"}


def _json_type(value: object) -> str:
    if isinstance(value, dict):
        return "dict:" + ",".join(sorted(value))
    return "number" if type(value) in (int, float) else type(value).__name__


def test_the_pack_rows_carry_collected_value_shapes(pack: dict, tmp_path: Path) -> None:
    seeded = _snapshot(tmp_path)
    wrong = []
    for table in ("tickets", "running"):
        for row in pack[table]:
            for key, value in row.items():
                shapes = {_json_type(seen[key]) for seen in seeded[table] if key in seen}
                if shapes - {"NoneType"} and _json_type(value) not in shapes:
                    wrong.append((table, row.get("record") or row.get("source"), key, _json_type(value), shapes))
    assert not wrong, wrong


def test_the_pack_renders_the_ticket_page_for_every_row(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path), **pack}
    addresses = {f'{row["repo"]}#{row["ticket_id"]}' for row in pack["tickets"]}
    for address in sorted(addresses):
        assert "No ticket chosen" not in ticket_view(snapshot, address), address


def _gates_body(page: str) -> str:
    match = re.search(r'<div id="bl-gates-body">(.*)</div></section></div>', page, flags=re.S)
    assert match, "backlog.html wraps the gate rows in #bl-gates-body"
    return match.group(1)


def _item(issue: str, reason: str | None) -> dict:
    blocked_by = {} if reason is None else {"blocked_by": _blocked_by(reason, C)}
    return {"repo": C, "issue": issue, "state": "waiting-blocked", **blocked_by}


def _variant(pack: dict, case: str) -> dict:
    snapshot = copy.deepcopy(pack)
    items = snapshot["feeder"]["items"]
    if case == "holder-and-bot":
        _holder_and_bot(snapshot)
    elif case == "no-feeder":
        snapshot["feeder"] = None
    elif case == "no-blocked-by":
        snapshot["feeder"]["items"] = [_item("8", None)]
    elif case == "named-twice":
        snapshot["feeder"]["items"] = [_item("2", f"waiting on #1, {C.upper()}#1")]
    elif case.startswith("unreadable-"):
        reasons = {"20": "waiting on a blocker cycle: #20 -> #10 -> #20", "30": "waiting on #10 (status unreadable)"}
        first = case.removeprefix("unreadable-")
        snapshot["feeder"]["items"] = [_item(issue, reasons[issue]) for issue in sorted(reasons, key=lambda i: i != first)]
    elif case.startswith("closed-"):
        reasons = {"20": "waiting on #70", "30": "waiting on #70 (closed as not planned)"}
        first = case.removeprefix("closed-")
        snapshot["feeder"]["items"] = [_item(issue, reasons[issue]) for issue in sorted(reasons, key=lambda i: i != first)]
    elif case == "then-skips-starts":
        second = next(item for item in items if item["issue"] == "102")
        second["blocked_by"] = _blocked_by("waiting on #50, #101", C)
    elif case.startswith("drop-"):
        drop = case.removeprefix("drop-").split("-")
        ticket = {"repo": C, "ticket_id": "77", "source": "#77", "pr": "77"}
        tickets, running = pack["tickets"][0], pack["running"][0]
        state = "review" if "you" in drop else "waiting-max"
        snapshot["tickets"] = [] if "factory" in drop else [dict(tickets, **ticket, state=state, wait=None)]
        snapshot["attention"]["items"] = [] if "driver" in drop else [dict(ticket, kind="needs-attention", detail="ci-stale")]
        snapshot["running"] = [] if "bot" in drop else [dict(running, **ticket, recipient="claude")]
        snapshot["feeder"]["items"] = [_item("199", "waiting on #77")]
    elif case == "awaiting-ok":
        snapshot["tickets"] = [dict(pack["tickets"][0], repo=C, ticket_id="77", source="#77", pr="77",
                                    state="merge-queue", wait={"why": "awaiting-ok", "comment_id": None, "detail": None})]
        snapshot["feeder"]["items"] = [_item("199", "waiting on #77")]
    elif case == "tracked-by-source":
        snapshot["feeder"]["items"] = [_item("199", "waiting on #50"), _item("198", "waiting on AUT-9")]
    return snapshot


PARITY = (
    "pack", "holder-and-bot", "no-feeder", "no-blocked-by", "named-twice", "unreadable-20", "unreadable-30",
    "closed-20", "closed-30", "then-skips-starts", "drop-", "drop-you", "drop-you-driver", "drop-you-driver-bot",
    "drop-you-driver-bot-factory", "awaiting-ok", "tracked-by-source",
)


@needs_node
@pytest.mark.parametrize("case", PARITY)
def test_the_script_draws_the_gates_the_server_draws(pack: dict, tmp_path: Path, case: str) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **_variant(pack, case)}
    out = run_harness(tmp_path / "run", POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "backlog",
                      ["bl-gates-body"], [])
    assert out["html"]["bl-gates-body"] == _gates_body(render_page(snapshot, "backlog.html"))


@needs_node
def test_a_poll_redraws_the_gates_and_keeps_each_strip_key(pack: dict, tmp_path: Path) -> None:
    first = {**_snapshot(tmp_path / "seed"), **pack}
    later = {**first, **_variant(pack, "holder-and-bot"), "generated_at_epoch": first["generated_at_epoch"] + 5}
    out = run_harness(tmp_path / "run", POLL_HARNESS, render_static_assets(first)["app.js"], first, "backlog",
                      ["bl-gates-body"], [["poll", later]])
    drawn = out["html"]["bl-gates-body"]
    assert drawn == _gates_body(render_page(later, "backlog.html"))
    assert set(_px_keys(_gates_body(render_page(first, "backlog.html")))) < set(_px_keys(drawn))


def test_the_backlog_page_is_served_under_the_strict_csp(pack: dict, tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    write_snapshot_pages(site, {**_snapshot(tmp_path / "seed"), **pack})
    mod, server, thread, request = _serve(site)
    try:
        status, headers, body = request("/backlog.html")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert status == 200
    assert headers["content-security-policy"] == mod.SECURITY_HEADERS["Content-Security-Policy"]
    page = body.decode("utf-8")
    assert '<script src="/app.js" defer></script>' in page
    assert "<script>" not in page and "<style>" not in page
    assert not re.search(r"\son[a-z]+\s*=", page, flags=re.I)
    for forbidden in ("http://", "https://", "url(", "data:", "@import", "//cdn"):
        assert forbidden not in page, forbidden
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "fetch(",
                 "requestAnimationFrame(", "http", "//"):
        assert sink not in backlog.SCRIPT, sink
