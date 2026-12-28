"""The Backlog gate model (#2442): one gate per blocker, Then, and who can clear it (SPEC section 7)."""

from __future__ import annotations

import copy
import html
import json
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import pytest

from lib import feeder
from lib.dashboard import (
    RECORDS, _blocked_by, collect_snapshot, render_pages, render_static_assets, write_snapshot_pages,
)
from lib.dashboard_page import PAGES, render_page
from lib.dashboard_pages import backlog
from lib.device_pool import free_slots
from lib.feeder_gates import GateLines, Progress, Ref, RefStatus, blocker_waits, github_ref, linear_status
from lib.machines_yml import Device, MachinesConfig
from tests.test_dashboard import add_job, add_ticket, make_db
from tests.dashboard_test_support import POLL_HARNESS, _snapshot, run_harness
from tests.test_dashboard_pixelstrip import _node, needs_node
from tests.test_dashboard_static import _serve
from tests.test_dashboard_story import _query, _story
from tests.test_dashboard_tickets import _css_selectors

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
    assert not started & {"120", "AUT-23", "130", "50"}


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
    rows = _rows(backlog.backlog_main(pack, show_all=True))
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
    rows = _rows(backlog.backlog_main(pack, show_all=True))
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


def test_the_server_rendered_backlog_is_read_only(pack: dict) -> None:
    page = backlog.backlog_main(pack, show_all=True)
    for tag in ("<form", "<input", "<select", "<textarea"):
        assert tag not in page, tag
    buttons = re.findall(r"<button\b([^>]*)>(.*?)</button>", page, flags=re.S)
    assert buttons
    for attrs, label in buttons:
        assert 'type="button"' in attrs, attrs
        is_filter = 'data-project="' in attrs
        is_show_all = 'data-action="show-all"' in attrs and _text(label) == "Show all gates"
        assert is_filter or is_show_all, (attrs, label)
    hrefs = re.findall(r'href="([^"]*)"', page)
    assert hrefs
    for href in hrefs:
        assert href in ("tickets.html", "inbox.html") or href.startswith("ticket.html#t="), href
    for token in ("fetch(", "XMLHttpRequest", "method=", "sendBeacon", "WebSocket"):
        assert token not in page, token
        assert token not in backlog.SCRIPT, token


SAMPLES = (
    "cleffy#285", "cleffy#310", "cleffy#347", "AUT-2298", "AUT-800", "AUT-2237", "AUT-2300", "factory#796",
    "factory#782", "factory#2112", "factory#2045", "factory#2125", "factory#2092", "PR #2131", "PR #2129",
    "1h 01m ago", "1h 10m ago", "second wave", "197", "110 already fed", "73", "2d 4h", "QA worker super",
    "both are in your inbox", "Decide them", "Label it ready", "Label them ready",
    "Open in Linear", "57 more tickets", "59 other blockers", "6 more today",
)


@pytest.mark.parametrize("feeder", ["pack", "none"])
def test_no_backlog_sample_or_placeholder_is_rendered(pack: dict, feeder: str) -> None:
    page = backlog.backlog_main(pack if feeder == "pack" else {**pack, "feeder": None})
    text = _text(page)
    assert not re.search(r"\[[^\]]*\]", text)
    assert not re.search(r"\bNEW\b", text)
    assert "not built yet" not in text
    for sample in SAMPLES:
        assert not re.search(rf"\b{re.escape(sample)}\b", text), sample
    if feeder == "pack":
        assert "Show all gates" in text
    else:
        assert "Show all gates" not in text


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
    page = backlog.backlog_main(_holder_and_bot(pack), show_all=True)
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
    page = backlog.backlog_main(_holder_and_bot(pack), show_all=True)
    canvases = [dict(re.findall(r'([\w-]+)="([^"]*)"', canvas)) for canvas in re.findall(r"<canvas [^>]*>", page)]
    bot = next(i for i, attrs in enumerate(canvases) if attrs.get("data-tint") == "codex")
    out = _node(tmp_path, "const attrs = " + json.dumps(canvases) + r""";
      found = attrs.map(a => canvas(a, 160, 8)); PX.bind(); out.bind = found.map(draws);
      frame(2000); out.frame = found.map(draws);
    """)
    assert all(draws >= 1 for draws in out["bind"]), out["bind"]
    assert out["frame"][bot] > out["bind"][bot]


def _pack_snapshot(tmp_path: Path, pack: dict) -> dict:
    records = {f'{row["repo"]}#{row["ticket_id"]}': {**row, "jobs": []} for row in pack["tickets"]}
    return {**_snapshot(tmp_path), **pack, RECORDS: records}


@needs_node
@pytest.mark.parametrize(("blocker", "address"), [("#50", f"{C}#60"), ("#60", f"{C}#60"), ("#52", f"{C}#52")])
def test_a_tracked_blocker_links_its_ticket(pack: dict, tmp_path: Path, blocker: str, address: str) -> None:
    pack["feeder"]["items"] = [{"repo": C, "issue": "199", "state": "waiting-blocked",
                                "blocked_by": _blocked_by(f"waiting on {blocker}", C)}]
    (row,) = _rows(backlog.backlog_main(pack)).values()
    (href,) = re.findall(r'href="([^"]+)"', row["way"])
    assert urllib.parse.unquote(href.removeprefix("ticket.html#t=")) == address
    assert _text(row["way"]) == f"cleffy{blocker}"
    story = _story(tmp_path, {**_pack_snapshot(tmp_path, pack), "queued": []}, href.removeprefix("ticket.html"))
    assert f'data-ticket="{address}"' in story


def test_every_backlog_css_selector_is_scoped_under_backlog() -> None:
    selectors = _css_selectors(backlog.CSS)
    assert selectors
    assert all(re.match(r"#backlog\b", selector) for selector in selectors), selectors


def test_backlog_css_loads_nothing() -> None:
    assert not [token for token in ("url(", "@import", "http", "data:", "//") if token in backlog.CSS]


def test_the_pack_renders_every_page(pack: dict, tmp_path: Path) -> None:
    pages = render_pages({**_snapshot(tmp_path), **pack})
    assert set(pages) >= set(PAGES)
    assert pages["backlog.html"].count('<li class="gate"') == backlog.GATE_LIMIT == 10


@pytest.mark.parametrize("table", ["tickets", "running"])
def test_the_pack_rows_carry_every_collected_key(pack: dict, tmp_path: Path, table: str) -> None:
    seeded = _snapshot(tmp_path)
    always = set.intersection(*(set(row) for row in seeded[table]))
    sometimes = set.union(*(set(row) for row in seeded[table]))
    for row in pack[table]:
        assert always <= set(row) <= sometimes, (table, row["ticket_id"], always - set(row), set(row) - sometimes)


def test_the_pack_feeder_carries_every_collected_key(pack: dict) -> None:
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


@needs_node
def test_the_pack_renders_the_ticket_page_for_every_row(pack: dict, tmp_path: Path) -> None:
    snapshot = _pack_snapshot(tmp_path, pack)
    for address in sorted(snapshot[RECORDS]):
        story = _story(tmp_path / address.replace("/", "-"), snapshot, _query(address))
        assert f'data-ticket="{html.escape(address)}"' in story, address


BL_HTML_IDS = ("bl-counters", "bl-filters", "bl-gates-body", "bl-start-body", "bl-fed-body")
BL_TEXT_IDS = ("bl-start-count", "bl-fed-count")
BL_PARITY_IDS = (*BL_HTML_IDS, *BL_TEXT_IDS)
BL_HARNESS_IDS = [*BL_PARITY_IDS, "bl-start", "bl-fed"]
BL_HARNESS = POLL_HARNESS.replace(
    "      steps.push({snap: Object.fromEntries(arg.map(id => [id, ids[id].children.map(c => c.html()).join('')])),\n"
    "        hidden: Object.fromEntries(arg.map(id => [id, !!ids[id].hidden]))});",
    "      steps.push({snap: Object.fromEntries(arg.map(id => [id, ids[id].children.map(c => c.html()).join('')])),\n"
    "        text: Object.fromEntries(arg.map(id => [id, ids[id].textContent])),\n"
    "        cls: Object.fromEntries(arg.map(id => [id, ids[id].className])),\n"
    "        hidden: Object.fromEntries(arg.map(id => [id, !!ids[id].hidden]))});",
)
BL_HARNESS = BL_HARNESS.replace(
    "global.fetch = (url, opts) => {",
    """let sessionReads = 0, replyToLabel;
const posts = [];
function response(status, body) {
  return {status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body)};
}
global.fetch = (url, opts) => {
  if (url === '/api/session') {
    sessionReads++;
    const session = JSON.parse(actionsText).find(([kind]) => kind === 'session');
    return Promise.resolve(session ? response(200, session[1]) : response(404, {}));
  }
  if (url === '/api/label') {
    posts.push({path: url, method: opts.method, body: JSON.parse(opts.body), csrf: opts.headers['X-Factory-CSRF']});
    return new Promise((resolve, reject) => { replyToLabel = ([status, body]) =>
      status ? resolve(response(status, body)) : reject(new Error('offline')); });
  }""",
).replace(
    "    } else if (kind === 'press') {",
    """    } else if (kind === 'label-buttons' || kind === 'click-label') {
      const buttons = [];
      function visit(node) {
        if (node.tagName === 'button' && ['Label it ready', 'Run this next…'].includes(node.textContent)) {
          const row = node.closest('li');
          const ref = row.attrs['data-gate'] || row.children[0].textContent;
          buttons.push({ref, label: node.textContent, disabled: !!node.disabled, row: row.textContent});
          if (kind === 'click-label' && ref === arg) fire(node, 'click');
        } else node.children.forEach(visit);
      }
      visit(body);
      if (kind === 'label-buttons') steps.push(buttons);
    } else if (kind === 'reply') {
      if (replyToLabel) replyToLabel(arg);
      await new Promise(resolve => setImmediate(resolve));
    } else if (kind === 'press') {""",
).replace("JSON.stringify({fetches, steps,", "JSON.stringify({sessionReads, posts, fetches, steps,")
BL_HARNESS = BL_HARNESS.replace(
    "global.location = {hash, reload: () => { console.log('RELOAD'); }, replace: (url) => { replaced.push(url); }};",
    "global.location = {hash, reload: () => { console.log('RELOAD'); }, replace: (url) => { replaced.push(url); }};\n"
    "global.history = {replaceState: (state, title, url) => {\n"
    "  const text = String(url);\n"
    "  const mark = text.indexOf('#');\n"
    "  location.hash = mark < 0 ? '' : text.slice(mark);\n"
    "}};",
).replace(
    "JSON.stringify({sessionReads, posts, fetches, steps,",
    "JSON.stringify({sessionReads, posts, fetches, steps, hash: location.hash,",
)


def _inner(markup: str, ident: str) -> str:
    match = re.search(rf'<(section|article|div|aside|nav|main|a|span)\b[^>]*\bid="{re.escape(ident)}"[^>]*>', markup)
    assert match, ident
    tag = match.group(1)
    depth = 0
    for item in re.finditer(rf"<(/?){tag}\b[^>]*>", markup[match.start() :]):
        depth += -1 if item.group(1) else 1
        if depth == 0:
            outer = markup[match.start() : match.start() + item.end()]
            return outer[outer.index(">") + 1 : outer.rindex("</")]
    raise AssertionError(f"unclosed {ident}")


def _server_parts(markup: str) -> dict[str, str]:
    return {
        **{ident: _inner(markup, ident) for ident in BL_HTML_IDS},
        **{ident: html.unescape(_inner(markup, ident)) for ident in BL_TEXT_IDS},
    }


def _without_label_actions(markup: str) -> str:
    return re.sub(r'<div class="bl-label-action">.*?</div>', "", markup, flags=re.S)


def _drawn_parts(snap_html: dict[str, str], snap_text: dict[str, str]) -> dict[str, str]:
    return {
        **{ident: _without_label_actions(snap_html[ident]) for ident in BL_HTML_IDS},
        **{ident: snap_text[ident] for ident in BL_TEXT_IDS},
    }


def _slots(*devices: dict) -> dict:
    return {
        "box": {"name": "box", "slot_max": 4},
        "held": {},
        "devices": [
            {"name": "box", "slot_max": 4, "held": 0, "enabled": True, "placeholder": False, "harnesses": ["codex"],
             **dev}
            for dev in devices
        ],
    }


def _item(issue: str, reason: str | None = None, *, repo: str = C, state: str = "waiting-blocked", **extra) -> dict:
    blocked_by = {} if reason is None or state != "waiting-blocked" else {"blocked_by": _blocked_by(reason, repo)}
    return {"repo": repo, "issue": issue, "title": f"Ticket {issue}", "state": state, "pr": None, "reason": reason,
            "fed_age_seconds": None, "tier": None, "own_tier": None, **blocked_by, **extra}


def test_counters_and_summary_line_cover_every_combination(pack: dict) -> None:
    idle_slots = _slots(
        {"name": "box", "slot_max": 5, "held": 1},
        {"name": "mac", "slot_max": 3, "enabled": False},
        {"name": "stub", "slot_max": 2, "placeholder": True},
    )
    running = [{"repo": C, "ticket_id": "52", "source": "#52", "pr": "52", "recipient": "codex", "device": "box"},
               {"repo": C, "ticket_id": "53", "source": "#53", "pr": "53", "recipient": "codex", "device": "box"},
               {"repo": C, "ticket_id": "54", "source": "#54", "pr": "54", "recipient": "qa", "device": "box"}]
    no_feeder = backlog.backlog_model({**pack, "feeder": None, "slots": idle_slots, "running": running})
    assert no_feeder.counters == backlog.Counters(None, None, None, None, 3)
    assert no_feeder.line == "No feeder snapshot yet."

    nothing = backlog.backlog_model({"feeder": {"items": [_item("1", state="fed", fed_age_seconds=60)]},
                                     "slots": idle_slots, "running": running})
    assert nothing.counters == backlog.Counters(1, 1, 0, 0, 3)
    assert nothing.line == "Nothing is waiting in the backlog."

    blocked_only = {"feeder": {"items": [_item("10", "waiting on #70")]}, "projects": [{"repo": C}]}
    assert backlog.backlog_model({**blocked_only, "slots": idle_slots, "running": running}).line == (
        "Nothing can start, and capacity is not why."
    )
    assert backlog.backlog_model(blocked_only).line == "Nothing can start, and no slots are idle."

    one_cap = {"feeder": {"items": [_item("120", "waiting on a free lane", state="waiting-capacity")]}}
    one_slot = _slots({"name": "box", "slot_max": 1, "held": 0})
    assert backlog.backlog_model({**one_cap, "slots": one_slot, "running": []}).line == (
        "1 ticket can start now, with 1 slot idle."
    )
    assert backlog.backlog_model(one_cap).line == "1 ticket can start as soon as a slot opens."

    two_cap = {"feeder": {"items": [
        _item("120", "waiting on a free lane", state="waiting-capacity"),
        _item("121", "waiting on a free lane", state="waiting-capacity"),
    ]}}
    assert backlog.backlog_model({**two_cap, "slots": idle_slots, "running": running}).line == (
        "2 tickets can start now, with 3 slots idle."
    )
    assert backlog.backlog_model(two_cap).line == "2 tickets can start as soon as a slot opens."

    one_you_one_ticket = {
        "tickets": [{"repo": C, "ticket_id": "50", "source": "#50", "pr": "50", "state": "waiting-max"}],
        "feeder": {"items": [_item("101", "waiting on #50")]},
    }
    assert backlog.backlog_model(one_you_one_ticket).line == (
        "Nothing can start, and no slots are idle. Clearing the decision in your inbox releases 1 ticket."
    )

    two_you_overlap = {
        "tickets": [
            {"repo": C, "ticket_id": "50", "source": "#50", "pr": "50", "state": "waiting-max"},
            {"repo": C, "ticket_id": "51", "source": "#51", "pr": "51", "state": "awaiting-ok"},
        ],
        "feeder": {"items": [
            _item("101", "waiting on #50"),
            _item("102", "waiting on #50, #51"),
            _item("103", "waiting on #51"),
        ]},
        "slots": idle_slots,
        "running": running,
    }
    assert backlog.backlog_model(two_you_overlap).line == (
        "Nothing can start, and capacity is not why. Clearing the 2 decisions in your inbox releases 3 tickets."
    )


def test_summary_reports_only_tickets_released_by_clearing_inbox_gates() -> None:
    blocked_by_you_and_nobody = {
        "projects": [{"repo": "org/clock"}],
        "tickets": [
            {"repo": "org/clock", "ticket_id": "410", "source": "#410", "pr": "410", "state": "waiting-max"},
        ],
        "feeder": {"items": [
            {
                "repo": "org/clock",
                "issue": "799",
                "title": "Blocked on two",
                "state": "waiting-blocked",
                "pr": None,
                "reason": "waiting on #410, #411",
                "blocked_by": [
                    {"kind": "ticket", "ref": "org/clock#410"},
                    {"kind": "ticket", "ref": "org/clock#411"},
                ],
                "fed_age_seconds": None,
                "tier": None,
                "own_tier": None,
            },
        ]},
    }
    line = backlog.backlog_model(blocked_by_you_and_nobody).line
    assert "releases" not in line and "releases 1 ticket" not in line

    mixed = {
        "projects": [{"repo": C}],
        "tickets": [
            {"repo": C, "ticket_id": "50", "source": "#50", "pr": "50", "state": "waiting-max"},
            {"repo": C, "ticket_id": "51", "source": "#51", "pr": "51", "state": "awaiting-ok"},
        ],
        "running": [
            {"repo": C, "ticket_id": "52", "source": "#52", "pr": "52", "recipient": "codex", "device": "box"},
        ],
        "feeder": {"items": [
            _item("101", "waiting on #50, #52"),
            _item("102", "waiting on #50"),
            _item("103", "waiting on #51, #70"),
        ]},
    }
    assert backlog.backlog_model(mixed).line.endswith(
        "Clearing the decision in your inbox releases 1 ticket."
    )

    two_you_one_ticket = {
        "projects": [{"repo": C}],
        "tickets": [
            {"repo": C, "ticket_id": "50", "source": "#50", "pr": "50", "state": "waiting-max"},
            {"repo": C, "ticket_id": "51", "source": "#51", "pr": "51", "state": "awaiting-ok"},
        ],
        "feeder": {"items": [
            _item("102", "waiting on #50, #51"),
        ]},
    }
    assert backlog.backlog_model(two_you_one_ticket).line.endswith(
        "Clearing the 2 decisions in your inbox releases 1 ticket."
    )


def test_idle_slots_exclude_draining_devices() -> None:
    draining_only = {
        "slots": _slots({"name": "box", "slot_max": 4, "held": 0, "drain": True, "harnesses": ["codex"]}),
        "running": [],
        "feeder": {"items": [_item("120", "waiting on a free lane", state="waiting-capacity")]},
    }
    pool_free = free_slots(
        MachinesConfig(devices=(Device("box", 4, {"codex": "codex-bot"}, drain=True),)),
        "codex",
        {},
    )
    model = backlog.backlog_model(draining_only)
    assert pool_free == 0
    assert model.counters.idle == pool_free == 0
    assert model.line == "1 ticket can start as soon as a slot opens."

    mixed = {
        "slots": _slots(
            {"name": "box", "slot_max": 4, "held": 0, "drain": True, "harnesses": ["codex"]},
            {"name": "mac", "slot_max": 3, "held": 1, "drain": False, "harnesses": ["codex"]},
        ),
        "running": [],
        "feeder": {"items": [_item("120", "waiting on a free lane", state="waiting-capacity")]},
    }
    assert backlog.backlog_model(mixed).counters.idle == 2


def test_project_filter_narrows_counters_gates_then_start_now_and_fed_today(pack: dict) -> None:
    snap = copy.deepcopy(pack)
    snap["slots"] = _slots({"name": "box", "slot_max": 5, "held": 0})
    snap["feeder"]["items"].append(
        _item("AUT-30", f"waiting on {C}#50", repo="aut0-code/aut0", state="waiting-blocked")
    )
    snap["feeder"]["items"].append(
        _item("AUT-40", None, repo="aut0-code/aut0", state="fed", pr="400", fed_age_seconds=120)
    )
    full = backlog.backlog_model(snap)
    assert full.projects == [
        backlog.ProjectOption("maxharris1/cleffy", "cleffy"),
        backlog.ProjectOption("aut0-code/aut0", "aut0"),
    ]
    assert full.counters == backlog.Counters(20, 3, 15, 2, 4)

    aut0 = backlog.backlog_model(snap, project="AUT0-CODE/AUT0")
    assert aut0.project == "aut0-code/aut0"
    assert aut0.counters == backlog.Counters(6, 1, 4, 1, 4)
    assert {g.key for g in aut0.gates} == {"AUT-9", "AUT-11", "AUT-20", f"{C}#50"}
    cross = next(g for g in aut0.gates if g.key == f"{C}#50")
    assert cross.who.kind == "you"
    assert _issues(cross.starts) == ["AUT-30"]
    assert cross.then == []
    assert _issues(full.start_now) == ["120", "AUT-23"]
    assert _issues(aut0.start_now) == ["AUT-23"]
    assert _issues(aut0.fed) == ["AUT-40"]
    assert aut0.line == (
        "1 ticket can start now, with 4 slots idle. Clearing the decision in your inbox releases 1 ticket."
    )
    page = backlog.backlog_main(snap, project="aut0-code/aut0")
    assert "labelled ready in aut0" in _text(page)

    unknown = backlog.backlog_model(snap, project="no/such-repo")
    assert unknown.project == ""
    assert unknown.counters == full.counters

    colliding = backlog.backlog_model({"feeder": {"items": [
        _item("1", state="fed", repo="org-b/app", fed_age_seconds=10),
        _item("2", state="fed", repo="org-a/app", fed_age_seconds=20),
    ]}})
    assert colliding.projects == [
        backlog.ProjectOption("org-a/app", "org-a/app"),
        backlog.ProjectOption("org-b/app", "org-b/app"),
    ]


def test_gate_limit_and_hidden_counts(pack: dict) -> None:
    model = backlog.backlog_model(pack)
    assert len(model.gates) == 14
    assert len(model.shown) == backlog.GATE_LIMIT == 10
    assert any(g.key == f"{C}#52" for g in model.shown)
    assert model.hidden == backlog.Hidden(tickets=4, blockers=4, files=1)
    page = backlog.backlog_main(pack)
    assert (
        "4 more tickets wait, spread over 4 other blockers. "
        "Some wait on a file another ticket is changing, not on a dependency."
    ) in _text(page)
    assert 'data-action="show-all"' in page

    expanded = backlog.backlog_model(pack, show_all=True)
    assert len(expanded.shown) == 14
    assert expanded.hidden == backlog.Hidden(0, 0, 0)
    assert 'data-action="show-all"' not in backlog.backlog_main(pack, show_all=True)

    eleven_no_file = {"feeder": {"items": [
        _item(str(200 + i), f"waiting on #{300 + i}") for i in range(11)
    ]}}
    m1 = backlog.backlog_model(eleven_no_file)
    assert m1.hidden == backlog.Hidden(tickets=1, blockers=1, files=0)
    text1 = _text(backlog.backlog_main(eleven_no_file))
    assert "1 more ticket waits, spread over 1 other blocker." in text1
    assert "Some wait on a file" not in text1

    overlap_items = [_item(str(200 + i), f"waiting on #{300 + i}") for i in range(10)]
    overlap_items[0] = _item("200", "waiting on #300, #999")
    m0 = backlog.backlog_model({"feeder": {"items": overlap_items}})
    assert m0.hidden == backlog.Hidden(tickets=0, blockers=1, files=0)
    assert "1 other blocker not shown." in _text(backlog.backlog_main({"feeder": {"items": overlap_items}}))


def test_can_start_now_panel_renders_order_tier_reason_and_empty_state() -> None:
    snap = {"feeder": {"items": [
        _item("120", "waiting on a free lane", state="waiting-capacity", tier=1, own_tier=1),
        _item("AUT-55", "waiting on codex slot", repo="aut0-code/aut0", state="waiting-capacity", tier=1, own_tier=2),
        _item("121", None, state="waiting-capacity", tier=2, own_tier=None, title=""),
    ]}}
    page = backlog.backlog_main(snap)
    assert 'id="bl-start-count">3 · in the order the feeder will take them</span>' in page
    assert 'class="panel" id="bl-start"' in page
    assert "It reorders tickets that can start and does not lift a gate." in _inner(page, "bl-start")
    body = _inner(page, "bl-start-body")
    rows = re.findall(r'<li class="bl-row">(.*?)</li>', body, flags=re.S)
    assert [_text(r) for r in rows] == [
        "cleffy#120 Ticket 120 tier 1 waiting on a free lane",
        "AUT-55 Ticket AUT-55 tier 1 (own 2) waiting on codex slot",
        "cleffy#121 tier 2 (own none)",
    ]

    empty = backlog.backlog_main({"feeder": {"items": []}})
    assert 'class="panel bl-empty" id="bl-start"' in empty
    assert "No ticket is free of a gate. When one is, it shows here with its tier and the slot it is waiting for." in _text(
        _inner(empty, "bl-start-body")
    )


def test_fed_today_panel_uses_local_midnight_orders_newest_caps_at_four_and_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        now = datetime(2026, 6, 15, 3, 0, 0).timestamp()
        snap = {
            "generated_at_epoch": now,
            "tickets": [
                {"repo": C, "ticket_id": "201", "source": "#200", "pr": "201", "state": "building"},
                {"repo": "aut0-code/aut0", "ticket_id": "AUT-10", "source": None, "pr": "99", "state": "building"},
            ],
            "feeder": {"items": [
                _item("200", state="fed", pr="201", fed_age_seconds=1800),
                _item("202", state="done", pr="203", fed_age_seconds=600),
                _item("AUT-10", repo="aut0-code/aut0", state="fed", pr="99", fed_age_seconds=900),
                _item("AUT-11", repo="aut0-code/aut0", state="fed", pr=None, fed_age_seconds=1200),
                _item("204", state="fed", pr=None, fed_age_seconds=3600),
                _item("205", state="fed", pr=None, fed_age_seconds=10800),
                _item("206", state="fed", pr=None, fed_age_seconds=10801),
                _item("207", "waiting on #1", state="waiting-blocked", fed_age_seconds=60),
            ]},
        }
        model = backlog.backlog_model(snap)
        assert _issues(model.fed) == ["202", "AUT-10", "AUT-11", "200", "204", "205"]
        assert _issues(model.fed_shown) == ["202", "AUT-10", "AUT-11", "200"]
        assert model.fed_more == 2

        page = backlog.backlog_main(snap)
        assert 'id="bl-fed-count">6 · most recent first</span>' in page
        body = _inner(page, "bl-fed-body")
        assert '<p class="bl-more">2 more today</p>' in body
        assert '<div class="bl-row"><b class="m">cleffy#202</b>' in body
        assert 'href="ticket.html#t=maxharris1%2Fcleffy%23203"' not in body
        assert 'href="ticket.html#t=aut0-code%2Faut0%23AUT-10"' in body
        assert 'href="ticket.html#t=maxharris1%2Fcleffy%23201"' in body
        assert '<div class="bl-row"><b class="m">AUT-11</b>' in body
        assert "→ PR #203" in body and "10m 00s ago" in body

        empty = backlog.backlog_main({"generated_at_epoch": now, "feeder": {"items": []}})
        assert 'class="panel bl-empty" id="bl-fed"' in empty
        assert _text(_inner(empty, "bl-fed-body")) == "Nothing fed today."
    finally:
        monkeypatch.undo()
        time.tzset()


@needs_node
def test_fed_today_links_only_resolvable_tickets(tmp_path: Path) -> None:
    db_path = tmp_path / "orch.db"
    log_path = tmp_path / "poller.log"
    now = datetime(2026, 6, 15, 12, 0, 0).timestamp()
    make_db(db_path)
    with sqlite3.connect(db_path) as connection:
        feeder.ensure_tables(connection)
        connection.execute("INSERT INTO feeder_poll (id, at) VALUES (1, ?)", (now - 30,))
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, pr_number, ticket_id, first_seen_at, seen_at, fed_at) "
            "VALUES ('org/tracker', '888', 'github', 'Fed ticket', 'codex', 'fed', 'low', ?, '988', '988', ?, ?, ?)",
            (now - 3600, now - 1800, now - 30, now - 900),
        )

    untracked_snap = collect_snapshot(db_path, log_path, now=now)
    untracked_body = _inner(backlog.backlog_main(untracked_snap), "bl-fed-body")
    assert "<a " not in untracked_body and "href=" not in untracked_body
    assert '<div class="bl-row"><b class="m">tracker#888</b>' in untracked_body

    with sqlite3.connect(db_path) as connection:
        add_job(connection, "q-888", repo="org/tracker", ticket_id="988", state="queued", created_at=now - 600)
    queued_snap = collect_snapshot(db_path, log_path, now=now)
    queued_body = _inner(backlog.backlog_main(queued_snap), "bl-fed-body")
    (queued_href,) = re.findall(r'href="([^"]+)"', queued_body)
    queued_addr = urllib.parse.unquote(queued_href.removeprefix("ticket.html#t="))
    queued_view = _story(tmp_path / "queued", queued_snap, _query(queued_addr))
    assert f'data-ticket="{queued_addr}"' in queued_view

    with sqlite3.connect(db_path) as connection:
        connection.execute("DELETE FROM jobs WHERE id = 'q-888'")
        add_ticket(connection, "org/tracker", "988", state="building")
    tracked_snap = collect_snapshot(db_path, log_path, now=now)
    tracked_body = _inner(backlog.backlog_main(tracked_snap), "bl-fed-body")
    (tracked_href,) = re.findall(r'href="([^"]+)"', tracked_body)
    tracked_addr = urllib.parse.unquote(tracked_href.removeprefix("ticket.html#t="))
    tracked_view = _story(tmp_path / "tracked", tracked_snap, _query(tracked_addr))
    assert f'data-ticket="{tracked_addr}"' in tracked_view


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
    elif case == "fed-more":
        snapshot["feeder"]["items"] += [
            _item("132", None, state="fed", pr="133", fed_age_seconds=300),
            _item("134", None, state="done", pr=None, fed_age_seconds=600),
            _item("AUT-40", None, repo="aut0-code/aut0", state="fed", pr=None, fed_age_seconds=900),
            _item("135", None, state="fed", pr="136", fed_age_seconds=1200),
        ]
    elif case == "no-can-start":
        snapshot["feeder"]["items"] = [i for i in items if i["state"] != "waiting-capacity"]
    elif case == "midnight-cutoff":
        snapshot["feeder"]["items"] = [
            _item("200", None, state="fed", pr="201", fed_age_seconds=300),
            _item("202", None, state="fed", pr="203", fed_age_seconds=86399),
        ]
    elif case == "two-you-gates":
        snapshot["tickets"].append(
            dict(pack["tickets"][0], repo=C, ticket_id="51", source="#51", pr="51", state="awaiting-ok")
        )
    elif case == "colliding-short-names":
        snapshot["feeder"]["items"] = [
            _item("1", "waiting on #9", repo="org-a/app"),
            _item("2", "waiting on #8", repo="org-b/app"),
        ]
    elif case == "mixed-you-nobody":
        snapshot["projects"] = [{"repo": C}]
        snapshot["tickets"] = [
            dict(pack["tickets"][0], repo=C, ticket_id="50", source="#50", pr="50", state="waiting-max"),
            dict(pack["tickets"][0], repo=C, ticket_id="51", source="#51", pr="51", state="awaiting-ok"),
        ]
        snapshot["running"] = [
            dict(pack["running"][0], repo=C, ticket_id="52", source="#52", pr="52", recipient="codex"),
        ]
        snapshot["feeder"]["items"] = [
            _item("101", "waiting on #50, #52"),
            _item("102", "waiting on #50"),
            _item("103", "waiting on #51, #70"),
        ]
    elif case == "you-blocked-by-other":
        snapshot["projects"] = [{"repo": "org/clock"}]
        snapshot["tickets"] = [
            dict(pack["tickets"][0], repo="org/clock", ticket_id="410", source="#410", pr="410", state="waiting-max"),
        ]
        snapshot["running"] = []
        snapshot["feeder"]["items"] = [_item("799", "waiting on #410, #411", repo="org/clock")]
    elif case == "draining-device":
        snapshot["slots"] = _slots(
            {"name": "box", "slot_max": 4, "held": 0, "drain": True},
            {"name": "mac", "slot_max": 3, "held": 1, "drain": False},
        )
        snapshot["running"] = []
        snapshot["feeder"]["items"] = [_item("120", "waiting on a free lane", state="waiting-capacity")]
    elif case == "fed-queued":
        snapshot["tickets"] = []
        snapshot["running"] = []
        snapshot["queued"] = [
            {"repo": C, "ticket_id": "988", "source": "#888", "pr": "988", "recipient": "codex", "action": "build"},
        ]
        snapshot["feeder"]["items"] = [
            _item("888", None, state="fed", pr="988", fed_age_seconds=300),
            _item("889", None, state="fed", pr="989", fed_age_seconds=600),
        ]
    return snapshot


PARITY = (
    "pack", "holder-and-bot", "no-feeder", "no-blocked-by", "named-twice", "unreadable-20", "unreadable-30",
    "closed-20", "closed-30", "then-skips-starts", "drop-", "drop-you", "drop-you-driver", "drop-you-driver-bot",
    "drop-you-driver-bot-factory", "awaiting-ok", "tracked-by-source", "fed-more", "no-can-start", "midnight-cutoff",
    "two-you-gates", "colliding-short-names", "mixed-you-nobody", "you-blocked-by-other", "draining-device",
    "fed-queued",
)


READY_BUTTON = (f"{C}#70", "Label it ready")
URGENT_BUTTON = ("cleffy#120", "Run this next…")
SIGN_IN = "Sign in as the approver to use this."


def _label_harness(tmp_path, snapshot, actions):
    return run_harness(tmp_path / "run", BL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot,
                       "backlog", BL_HARNESS_IDS, actions)


@needs_node
@pytest.mark.parametrize("session", [None, {"signed_in": False}, {"signed_in": True, "login": "max", "csrf": "test"}])
def test_backlog_label_buttons_only_on_eligible_github_rows(pack: dict, tmp_path: Path, session) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    linear = "aut0-code/aut0"
    snapshot["feeder"]["items"] += [
        _item("301", f"waiting on {linear}#7, #130, #131, #330, #331, #70 (closed as not planned)", repo=C),
        _item("7", state="waiting-capacity", repo=linear),
    ]
    snapshot["tickets"] = [row for row in snapshot["tickets"] if row["source"] != "#130"]
    snapshot["queued"] = [{"repo": C, "ticket_id": "333", "pr": "330", "source": "#331"}]
    actions = [["session", session]] if session is not None else []
    out = _label_harness(tmp_path, snapshot, actions + [
        ["press", ["data-action", "show-all"]], ["label-buttons", None], ["click-label", "cleffy#120"],
    ])
    (buttons,) = out["steps"]
    assert [(b["ref"], b["label"]) for b in buttons] == [URGENT_BUTTON]
    assert out["sessionReads"] == 1
    signed_in = bool(session and session["signed_in"])
    assert buttons[0]["disabled"] == (not signed_in)
    assert (SIGN_IN in buttons[0]["row"]) == (not signed_in)
    assert len(out["posts"]) == int(signed_in)


@needs_node
@pytest.mark.parametrize("session", [None, {"signed_in": False}])
def test_signed_out_backlog_label_buttons(pack: dict, tmp_path: Path, session) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    actions = [["session", session]] if session is not None else []
    out = _label_harness(tmp_path, snapshot, actions + [
        ["press", ["data-action", "show-all"]], ["label-buttons", None],
        ["click-label", READY_BUTTON[0]], ["click-label", URGENT_BUTTON[0]],
    ])
    (buttons,) = out["steps"]
    assert [(b["ref"], b["label"]) for b in buttons] == [READY_BUTTON, URGENT_BUTTON]
    assert all(b["disabled"] and SIGN_IN in b["row"] for b in buttons)
    assert out["posts"] == []


@needs_node
@pytest.mark.parametrize("op,button", [("ready", READY_BUTTON), ("urgent", URGENT_BUTTON)])
@pytest.mark.parametrize("status,data,feedback", [
    (201, {"result": "labelled"}, "Labelled. The factory acts on its next poll, usually within 4 minutes."),
    (200, {"result": "already"}, "Already labelled."),
    (403, {"error": "not-approver"}, "Only the factory's approver can apply this label."),
    (409, {"error": "closed"}, "This issue is closed."),
    (404, {"error": "not-in-snapshot"}, "This issue is no longer eligible in the latest snapshot."),
    (409, {"error": "no-such-label"}, "This label does not exist in the GitHub repository."),
    (502, {"error": "github", "github_status": 403}, "GitHub returned HTTP 403 for this label request."),
    (502, {"error": "github", "github_status": 429}, "GitHub is limiting label requests. Try again later."),
    (0, {}, "The dashboard could not confirm whether the label was applied."),
])
def test_backlog_label_click_survives_poll(pack: dict, tmp_path: Path, op, button, status, data, feedback) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    snapshot["feeder"]["items"].insert(0, _item("119", state="waiting-capacity"))
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    later["feeder"]["items"][0]["title"] = "Updated by the next poll"
    login = "someone-else" if data.get("error") == "not-approver" else "max"
    out = _label_harness(tmp_path, snapshot, [
        ["session", {"signed_in": True, "login": login, "csrf": "label-test"}],
        ["press", ["data-action", "show-all"]], ["label-buttons", None],
        ["click-label", button[0]], ["poll", later], ["label-buttons", None], ["click-label", button[0]],
        ["reply", [status, data]], ["label-buttons", None],
    ])
    before, pending, after = out["steps"]
    for buttons in (before, pending, after):
        assert [(b["ref"], b["label"]) for b in buttons] == [
            READY_BUTTON, ("cleffy#119", "Run this next…"), URGENT_BUTTON,
        ]
    assert not any(b["disabled"] or SIGN_IN in b["row"] for b in before)
    assert "Updated by the next poll" in pending[1]["row"]
    assert [b["ref"] for b in pending if b["disabled"]] == [button[0]]
    assert [b["ref"] for b in pending if "Applying label…" in b["row"]] == [button[0]]
    assert [b["ref"] for b in after if feedback in b["row"]] == [button[0]]
    assert out["posts"] == [{"path": "/api/label", "method": "POST", "body": {
        "op": op, "ref": f"{C}#{'70' if op == 'ready' else '120'}"}, "csrf": "label-test"}]
    assert out["sessionReads"] == 1


@needs_node
def test_ready_uses_blocker_project_across_filters(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    snapshot["feeder"]["items"].append(_item("AUT-44", f"waiting on {C}#70, {C}#130, {C}#131", repo="aut0-code/aut0"))
    snapshot["tickets"] = []
    out = _label_harness(tmp_path, snapshot, [
        ["press", ["data-project", "aut0-code/aut0"]], ["label-buttons", None],
    ])
    (buttons,) = out["steps"]
    assert [(b["ref"], b["label"]) for b in buttons] == [READY_BUTTON]


@needs_node
@pytest.mark.parametrize("case", PARITY)
def test_the_script_draws_the_backlog_the_server_draws(pack: dict, tmp_path: Path, case: str) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **_variant(pack, case)}
    out = run_harness(tmp_path / "run", BL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "backlog",
                      BL_HARNESS_IDS, [])
    expected = _server_parts(render_page(snapshot, "backlog.html"))
    assert _drawn_parts(out["html"], out["text"]) == expected


@needs_node
def test_the_project_filter_narrows_rows_and_counts(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    out = run_harness(
        tmp_path / "run", BL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "backlog",
        BL_HARNESS_IDS,
        [
            ["press", ["data-project", "aut0-code/aut0"]],
            ["snap", list(BL_HARNESS_IDS)],
            ["press", ["data-project", ""]],
            ["snap", list(BL_HARNESS_IDS)],
        ],
    )
    filtered_step, restored_step = out["steps"][0], out["steps"][1]
    filtered_parts = _drawn_parts(filtered_step["snap"], filtered_step["text"])
    restored_parts = _drawn_parts(restored_step["snap"], restored_step["text"])
    assert filtered_parts == _server_parts(backlog.backlog_main(snapshot, project="aut0-code/aut0"))
    assert restored_parts == _server_parts(backlog.backlog_main(snapshot))
    assert "bl-empty" not in filtered_step["cls"]["bl-start"]
    assert "bl-empty" in filtered_step["cls"]["bl-fed"]
    assert "bl-empty" not in restored_step["cls"]["bl-start"]
    assert "bl-empty" not in restored_step["cls"]["bl-fed"]
    idle_before = re.search(r'data-counter="idle"><span[^>]*>([^<]+)', restored_parts["bl-counters"]).group(1)
    idle_after = re.search(r'data-counter="idle"><span[^>]*>([^<]+)', filtered_parts["bl-counters"]).group(1)
    assert idle_after == idle_before


def _backlog_page(tmp_path: Path, snapshot: dict, actions: list, hash_: str = "") -> dict:
    return run_harness(
        tmp_path / "run", BL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "backlog",
        BL_HARNESS_IDS, actions, hash_,
    )


@needs_node
def test_a_valid_project_hash_draws_that_project_and_keeps_the_hash(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    hash_ = f"#project={C}"
    out = _backlog_page(tmp_path, snapshot, [], hash_)
    assert out["hash"] == hash_
    assert _drawn_parts(out["html"], out["text"]) == _server_parts(backlog.backlog_main(snapshot, project=C))


@needs_node
def test_an_unknown_project_hash_draws_every_gate_and_keeps_the_hash(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    hash_ = "#project=no/such-repo"
    out = _backlog_page(tmp_path, snapshot, [], hash_)
    assert out["hash"] == hash_
    assert _drawn_parts(out["html"], out["text"]) == _server_parts(backlog.backlog_main(snapshot))


@needs_node
def test_pressing_a_project_pill_writes_the_project_hash(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    out = _backlog_page(tmp_path, snapshot, [["press", ["data-project", C]]])
    assert out["hash"] == f"#project={C}"
    assert _drawn_parts(out["html"], out["text"]) == _server_parts(backlog.backlog_main(snapshot, project=C))


@needs_node
def test_pressing_all_clears_the_project_hash(pack: dict, tmp_path: Path) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    out = _backlog_page(tmp_path, snapshot, [["press", ["data-project", ""]]], f"#project={C}")
    assert out["hash"] == ""
    assert _drawn_parts(out["html"], out["text"]) == _server_parts(backlog.backlog_main(snapshot))


@needs_node
def test_show_all_gates_reveals_hidden_gates_and_survives_poll(pack: dict, tmp_path: Path) -> None:
    first = {**_snapshot(tmp_path / "seed"), **pack}
    later = {**first, **_variant(pack, "holder-and-bot"), "generated_at_epoch": first["generated_at_epoch"] + 5}
    out = run_harness(
        tmp_path / "run", BL_HARNESS, render_static_assets(first)["app.js"], first, "backlog",
        BL_HARNESS_IDS,
        [
            ["press", ["data-action", "show-all"]],
            ["snap", ["bl-gates-body"]],
            ["poll", later],
            ["snap", ["bl-gates-body"]],
            ["press", ["data-project", "aut0-code/aut0"]],
            ["press", ["data-project", ""]],
            ["snap", ["bl-gates-body"]],
        ],
    )
    expanded, polled, reset = (_without_label_actions(step["snap"]["bl-gates-body"]) for step in out["steps"])
    assert expanded == _inner(backlog.backlog_main(first, show_all=True), "bl-gates-body")
    assert polled == _inner(backlog.backlog_main(later, show_all=True), "bl-gates-body")
    assert reset == _inner(backlog.backlog_main(later), "bl-gates-body")
    assert set(_px_keys(expanded)) < set(_px_keys(polled))


@needs_node
def test_a_poll_redraws_the_gates_and_keeps_each_strip_key(pack: dict, tmp_path: Path) -> None:
    first = {**_snapshot(tmp_path / "seed"), **pack}
    later = {**first, **_variant(pack, "holder-and-bot"), "generated_at_epoch": first["generated_at_epoch"] + 5}
    out = run_harness(tmp_path / "run", BL_HARNESS, render_static_assets(first)["app.js"], first, "backlog",
                      BL_HARNESS_IDS, [["poll", later]])
    expected = _server_parts(render_page(later, "backlog.html"))
    assert _drawn_parts(out["html"], out["text"]) == expected
    assert "gate-maxharris1/cleffy#52" in _px_keys(out["html"]["bl-gates-body"])


def _pressed_projects(markup: str) -> list[str]:
    return [html.unescape(repo) for repo in re.findall(
        r'data-project="([^"]*)"[^>]*aria-pressed="true"', markup)]


def _without_project(snapshot: dict, repo: str, epoch_offset: int) -> dict:
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + epoch_offset
    later["feeder"]["items"] = [item for item in later["feeder"]["items"] if item["repo"] != repo]
    return later


@needs_node
def test_a_vanished_project_filter_resets_to_all_on_poll(pack: dict, tmp_path: Path) -> None:
    first = {**_snapshot(tmp_path / "seed"), **pack}
    gone = _without_project(first, C, 5)
    back = copy.deepcopy(first)
    back["generated_at_epoch"] = first["generated_at_epoch"] + 10
    out = run_harness(
        tmp_path / "run", BL_HARNESS, render_static_assets(first)["app.js"], first, "backlog",
        BL_HARNESS_IDS,
        [
            ["press", ["data-project", C]],
            ["snap", ["bl-filters"]],
            ["poll", gone],
            ["snap", list(BL_PARITY_IDS)],
            ["poll", back],
            ["snap", ["bl-filters"]],
        ],
    )
    selected, vanished, returned = out["steps"]
    assert [_pressed_projects(step["snap"]["bl-filters"]) for step in (selected, vanished, returned)] == [
        [C], [""], [""]]
    assert _drawn_parts(vanished["snap"], vanished["text"]) == _server_parts(backlog.backlog_main(gone))
    assert out["hash"] == ""
    reloaded = _backlog_page(tmp_path / "reload", back, [["snap", ["bl-filters"]]], out["hash"])
    assert _pressed_projects(reloaded["steps"][0]["snap"]["bl-filters"]) == [""]
    assert reloaded["hash"] == ""


@needs_node
def test_a_project_opened_from_the_hash_clears_it_when_that_project_leaves(pack: dict, tmp_path: Path) -> None:
    first = {**_snapshot(tmp_path / "seed"), **pack}
    gone = _without_project(first, C, 5)
    out = _backlog_page(tmp_path, first, [["poll", gone], ["snap", ["bl-filters"]]], f"#project={C}")
    assert _pressed_projects(out["steps"][0]["snap"]["bl-filters"]) == [""]
    assert out["hash"] == ""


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


@needs_node
@pytest.mark.parametrize("retry", [False, True])
def test_a_label_github_refuses_twice_offers_a_sign_in_on_that_row(pack: dict, tmp_path: Path, retry: bool) -> None:
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    out = _label_harness(tmp_path, snapshot, [
        ["session", {"signed_in": True, "login": "max", "csrf": "label-test"}],
        ["press", ["data-action", "show-all"]], ["click-label", READY_BUTTON[0]],
        ["reply", [502, {"error": "github", "github_status": 401, **({"retry": True} if retry else {})}]],
        ["label-buttons", None],
    ])
    (buttons,) = out["steps"]
    said = [b["ref"] for b in buttons if "GitHub returned HTTP 401 for this label request." in b["row"]]
    offered = [b["ref"] for b in buttons if "Sign in with GitHub" in b["row"]]
    assert said == [READY_BUTTON[0]] and offered == ([] if retry else said)
    assert all(b["disabled"] is not retry for b in buttons)
