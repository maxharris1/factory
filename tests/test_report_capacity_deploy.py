from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from lib import report_measures
from lib.dashboard_pages import report
from lib.dashboard_pages.report import FactSpec
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_report import KNOWN, MEASURES, SPANS, _measured, _mfacts, _window
from tests.test_report_shipped_hold import _card, _lane

seeded = mc_seeded
CAPACITY = "Is the capacity used?"
FLOW = "How much of a ticket is waiting?"
LABELS = {
    "capacity": ("slots busy", "jobs timed"),
    "landing_to_prod": ("landing to prod median", "landing to prod 90th"),
}


def test_the_cards_read_capacity_and_landing_to_prod() -> None:
    specs = {question: rows for question, _, rows in report.MEASURES}
    assert specs[CAPACITY] == (
        FactSpec("slots busy", "capacity", None, "busy_share", "share"),
        FactSpec("jobs timed", "capacity", None, "jobs_timed", "count"),
    )
    assert specs[FLOW][-2:] == (
        FactSpec("landing to prod median", "landing_to_prod", None, "p50_seconds", "duration"),
        FactSpec("landing to prod 90th", "landing_to_prod", None, "p90_seconds", "duration"),
    )
    assert all(specs.values())


@pytest.mark.parametrize("key", SPANS)
def test_windowed_facts_appear_on_their_cards(seeded: dict, key: str) -> None:
    html = report.render_main(_measured(seeded, MEASURES), _window(key))
    for question, block in ((CAPACITY, "capacity"), (FLOW, "landing_to_prod")):
        card = _card(html, question)
        for label in LABELS[block]:
            assert f"<span>{label}</span><b>{KNOWN[key][label]}</b>" in card


@pytest.mark.parametrize("key", SPANS)
@pytest.mark.parametrize("block", LABELS)
@pytest.mark.parametrize("state", ["absent", "null-spans", "unknown-leaves"])
def test_unavailable_facts_leave_other_values_intact(seeded: dict, key: str, block: str, state: str) -> None:
    measures = MEASURES.copy()
    data = measures.pop(block)
    if state == "null-spans":
        measures[block] = dict.fromkeys(data)
    elif state == "unknown-leaves":
        measures[block] = {span: dict.fromkeys(values, "unknown") for span, values in data.items()}
    html = report.render_main(_measured(seeded, measures), _window(key))
    assert _mfacts(html) == KNOWN[key] | dict.fromkeys(LABELS[block], "unknown")


@pytest.mark.parametrize("key, measures", [("week", None), ("all", MEASURES)])
def test_no_measures_or_no_window_reads_unknown(seeded: dict, key: str, measures: dict | None) -> None:
    facts = _mfacts(report.render_main(_measured(seeded, measures), _window(key)))
    for labels in LABELS.values():
        for label in labels:
            assert facts[label] == "unknown"


def test_the_seeded_lane_times_capacity_and_a_deploy(tmp_path: Path) -> None:
    now = time.time()
    queue = _lane().seed(tmp_path, now)
    with sqlite3.connect(queue.path) as connection:
        measures = report_measures.measures(connection, now, total_slots=2)
    for span in SPANS.values():
        capacity = measures["capacity"][span]
        assert capacity["jobs_timed"] > 0
        assert 0 <= capacity["busy_share"] <= 1
        deploy = measures["landing_to_prod"][span]
        assert deploy["deploys"] == 1
        assert deploy["p50_seconds"] == deploy["p90_seconds"] == 40
