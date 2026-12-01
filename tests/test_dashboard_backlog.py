"""The Backlog gate model (#2442): one gate per blocker, Then, and who can clear it (SPEC section 7)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from lib.dashboard import _blocked_by
from lib.dashboard_pages import backlog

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


def test_a_snapshot_without_feeder_items_has_no_gates(pack: dict) -> None:
    assert backlog.gates({**pack, "feeder": None}) == []
