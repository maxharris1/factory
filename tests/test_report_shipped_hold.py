from __future__ import annotations

import copy
import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest

from lib import report_measures
from lib.dashboard_pages import report
from lib.dashboard_pages.report import FactSpec
from lib.queue import SQLiteJobQueue
from tests.test_dashboard_mc_shell import seeded  # noqa: F401
from tests.test_dashboard_report import KNOWN, MEASURES, _measured, _measures_html, _mfacts, _window

ROOT = Path(__file__).resolve().parent.parent
QUESTION = "Did shipped work hold?"
LABELS = ("held cleanly", "shipped timed", "regressions", "reverts", "main breaks")
HOLD = MEASURES["shipped_hold"]
READS = {
    "week": {"held cleanly": "83%", "shipped timed": "6", "regressions": "1", "reverts": "0", "main breaks": "1"},
    "four_weeks": {"held cleanly": "91%", "shipped timed": "23", "regressions": "2", "reverts": "1",
                   "main breaks": "0"},
}
UNKNOWN = {label: "unknown" for label in LABELS}


def _hold(hold: dict | None) -> dict:
    out = copy.deepcopy(MEASURES)
    del out["shipped_hold"]
    if hold is not None:
        out["shipped_hold"] = hold
    return out


def _card(html: str, question: str) -> str:
    cards = _measures_html(html).split('<div class="mc-rp-mcard">')[1:]
    (card,) = (c for c in cards if f'<span class="mc-rp-lab">{question}</span>' in c)
    return card


def _held(facts: dict[str, str]) -> dict[str, str]:
    return {label: facts[label] for label in LABELS}


def test_the_shipped_hold_card_reads_the_shipped_hold_block() -> None:
    specs = {question: specs for question, _, specs in report.MEASURES}
    assert specs[QUESTION] == (
        FactSpec("held cleanly", "shipped_hold", None, "held_share", "share"),
        FactSpec("shipped timed", "shipped_hold", None, "tickets", "count"),
        FactSpec("regressions", "shipped_hold", None, "regressions", "count"),
        FactSpec("reverts", "shipped_hold", None, "reverts", "count"),
        FactSpec("main breaks", "shipped_hold", None, "main_breaks", "count"),
    )
    assert specs["Is the capacity used?"] is None


@pytest.mark.parametrize("key", ["week", "four_weeks"])
def test_the_card_draws_each_windows_values(seeded: dict, key: str) -> None:  # noqa: F811
    html = report.render_main(_measured(seeded, MEASURES), _window(key))
    facts = _mfacts(html)
    assert _held(facts) == READS[key]
    assert facts == KNOWN[key]
    card = _card(html, QUESTION)
    assert "not measured yet" not in card
    assert "Fixes or reverts within 7 days of ship" in card


@pytest.mark.parametrize("measures", [
    pytest.param(_hold(None), id="no-shipped-hold"),
    pytest.param(_hold({"last_7_days": None, "last_28_days": None}), id="null-spans"),
    pytest.param(_hold({span: dict.fromkeys(HOLD[span], "unknown") for span in HOLD}), id="unknown-leaves"),
])
@pytest.mark.parametrize("key", ["week", "four_weeks"])
def test_a_missing_or_unknown_hold_reads_unknown_and_leaves_the_other_cards(
    seeded: dict, measures: dict, key: str,  # noqa: F811
) -> None:
    html = report.render_main(_measured(seeded, measures), _window(key))
    assert _mfacts(html) == dict(KNOWN[key], **UNKNOWN)


def test_no_measures_and_the_all_time_window_read_unknown(seeded: dict) -> None:  # noqa: F811
    assert _held(_mfacts(report.render_main(_measured(seeded, None)))) == UNKNOWN
    assert _held(_mfacts(report.render_main(_measured(seeded, MEASURES), _window("all")))) == UNKNOWN


def test_a_zero_held_share_reads_zero_not_unknown(seeded: dict) -> None:  # noqa: F811
    hold = copy.deepcopy(HOLD)
    hold["last_7_days"].update(held_share=0, tickets=0, regressions=0, main_breaks=0)
    facts = _mfacts(report.render_main(_measured(seeded, _hold(hold))))
    assert _held(facts) == {"held cleanly": "0%", "shipped timed": "0", "regressions": "0", "reverts": "0",
                            "main breaks": "0"}


def _lane():
    spec = importlib.util.spec_from_file_location("qa_dashboard_lane", ROOT / "deploy" / "qa-dashboard-lane.py")
    assert spec is not None and spec.loader is not None
    lane = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lane)
    return lane


def test_the_seeded_lane_has_a_shipped_ticket_that_regressed_and_broke_main(tmp_path: Path) -> None:
    lane = _lane()
    now = time.time()
    clock = [now]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: clock[0])
    lane.seed_tickets(queue, clock, now)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        hold = report_measures.measures(connection, now)["shipped_hold"]
    for span in ("last_7_days", "last_28_days"):
        assert {k: hold[span][k] for k in ("tickets", "held_share", "regressions", "reverts", "main_breaks")} == {
            "tickets": 1, "held_share": 0.0, "regressions": 1, "reverts": 0, "main_breaks": 1}, span
