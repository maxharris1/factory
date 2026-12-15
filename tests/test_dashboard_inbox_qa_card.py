import hashlib
import html
import json
import sqlite3
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, inbox_json, render_static_assets, snapshot_text, tickets_json
from tests.dashboard_test_support import _lane, _make_lane_evidence, _run, needs_node, run_harness
from tests.test_dashboard import NOW, add_ticket, make_db
from tests.test_dashboard_inbox import INBOX_HARNESS, _bumped, _snaps
from tests.test_dashboard_inbox_packets import HOLD_REASONS, QA_RUN, REPO, WAITING, _ship_hold
from tests.test_dashboard_qa_run import QA_SESSION, SUMMARY_SESSIONS


OTHER = "41"
QA_HARNESS = INBOX_HARNESS.replace(
    "    } else if (kind === 'posted') {",
    "    } else if (kind === 'asked') {\n"
    "      steps.push({asked: apiCalls.filter(url => url.startsWith('/api/qa/runs/')).length});\n"
    "    } else if (kind === 'posted') {",
)
DETAIL = {"run_id": QA_RUN, "state": "reported", "verdict": "FAIL", "lanes": [], "scenarios": [
    {"id": "qa-1", "result": "verified", "pass_test": "The list loads.", "observed": "It loaded."},
    {"id": "qa-2", "result": "failed", "pass_test": "The card shows the chip.", "observed": "No chip showed."},
    {"id": "qa-3", "result": "verified", "pass_test": "The link opens.", "observed": "It opened."},
    {"id": "qa-4", "result": "needs-human", "pass_test": "The colours read well.", "observed": "Hard to judge."},
]}


def _snapshot(tmp_path: Path, other: bool = False) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    evidence = _make_lane_evidence(tmp_path / "qa-evidence", QA_RUN)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, WAITING, state="awaiting-ok")
        _ship_hold(connection, "visual-qa-review")
        _run(connection, QA_RUN, WAITING, repo=REPO, result="FAIL", finished_at=NOW - 400, evidence_dir=str(evidence))
        results = {"qa-1": "verified", "qa-2": "failed", "qa-3": "verified", "qa-4": "needs-human"}
        _lane(connection, QA_RUN, 0, list(results), results=results)
        _run(connection, "a" * 32, WAITING, repo=REPO, head="other", result="PASS", finished_at=NOW - 100)
        if other:
            add_ticket(connection, REPO, OTHER, state="awaiting-ok")
            _ship_hold(connection, HOLD_REASONS, ticket_id=OTHER)
    return collect_snapshot(db, tmp_path / "orch.log", now=NOW)


def test_tickets_json_matches_the_bytes_from_4ed347f7(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    for record in snapshot["ticket_records"].values():
        assert record.pop("knowledge") == {"jobs": [], "more": 0}
    data = tickets_json(snapshot).encode()
    assert hashlib.sha256(data).hexdigest() == "24920e353aac81e7cd6881b10af1f51df82e005c1e0de74a85482e3db1d44538"


def _select_qa(tmp_path: Path, session: dict) -> dict:
    snapshot = _snapshot(tmp_path)
    status = json.loads(snapshot_text(snapshot, "status.json"))
    api = {"/api/session": session, "inbox.json": {"status": 200, "body": json.loads(inbox_json(snapshot))}}
    snap = ["snap", ["in-card"]]
    actions = [["click", {"attr": {"data-key": f"{REPO}#{WAITING}"}}], ["settle", None], snap]
    poll = status
    for _ in range(3):
        poll = _bumped(poll)
        actions.extend([["poll", poll], snap])
    return run_harness(tmp_path, INBOX_HARNESS, render_static_assets(snapshot)["app.js"], status, "inbox",
                       ["in-list", "in-card", "in-toast"], actions, tickets=tickets_json(snapshot), evals=api)


@needs_node
@pytest.mark.parametrize("session", [
    *[pytest.param(session, id=name) for name, session in SUMMARY_SESSIONS.items()],
    pytest.param({"status": 200, "body": {"signed_in": False, "qa_detail": True}}, id="signed out on a live server"),
])
def test_summary_links_to_the_static_run_without_detail_requests(tmp_path: Path, session: dict) -> None:
    out = _select_qa(tmp_path, session)
    assert out["fetches"] == 4
    assert out["tickets"] == 1
    assert not [url for url in out["api"] if url.startswith("/api/qa/runs/")]
    for snap in _snaps(out):
        card = snap["in-card"]
        assert f'href="/qa/runs/{QA_RUN}">Open the QA run</a>' in card
        assert ">FAIL</span>" in card
        assert "2 of 4 verified" in card


@needs_node
def test_signed_in_with_detail_links_to_the_held_run_on_the_ticket(tmp_path: Path) -> None:
    out = _select_qa(tmp_path, QA_SESSION)
    href = f"ticket.html#t=maxharris1%2Fcleffy%2340&qa={QA_RUN}"
    assert f'href="{href}">Open the QA run</a>' in html.unescape(out["html"]["in-card"])


def _select_with_detail(tmp_path: Path, detail: dict) -> dict:
    snapshot = _snapshot(tmp_path, other=True)
    status = json.loads(snapshot_text(snapshot, "status.json"))
    api = {"/api/session": QA_SESSION, f"/api/qa/runs/{QA_RUN}": detail,
           "inbox.json": {"status": 200, "body": json.loads(inbox_json(snapshot))}}
    snap = ["snap", ["in-card"]]
    actions = [["click", {"attr": {"data-key": f"{REPO}#{WAITING}"}}], ["settle", None], ["asked", None], snap]
    poll = status
    for _ in range(3):
        poll = _bumped(poll)
        actions.extend([["poll", poll], ["settle", None], ["asked", None], snap])
    actions.extend([["click", {"attr": {"data-key": f"{REPO}#{OTHER}"}}], ["settle", None], ["asked", None],
                    ["click", {"attr": {"data-key": f"{REPO}#{WAITING}"}}], ["settle", None], ["asked", None], snap])
    return run_harness(tmp_path, QA_HARNESS, render_static_assets(snapshot)["app.js"], status, "inbox",
                       ["in-list", "in-card", "in-toast"], actions, tickets=tickets_json(snapshot), evals=api)


@needs_node
def test_selecting_reads_the_detail_once_per_selection(tmp_path: Path) -> None:
    out = _select_with_detail(tmp_path, {"status": 200, "body": DETAIL})
    assert [step["asked"] for step in out["steps"] if "asked" in step] == [1, 1, 1, 1, 1, 2]


@needs_node
def test_the_card_shows_the_scenarios_that_did_not_pass(tmp_path: Path) -> None:
    out = _select_with_detail(tmp_path, {"status": 200, "body": DETAIL})
    for snap in _snaps(out):
        card = html.unescape(snap["in-card"])
        assert ">FAIL</span>" in card
        assert "2 of 4 verified" in card
        assert "qa-2" in card and "The card shows the chip." in card and "No chip showed." in card
        assert "qa-4" in card and "The colours read well." in card and "Hard to judge." in card
        assert "qa-1" not in card and "qa-3" not in card
        assert f'href="ticket.html#t=maxharris1%2Fcleffy%2340&qa={QA_RUN}">Open the QA run</a>' in card


@needs_node
def test_a_failed_read_keeps_the_summary_and_says_so(tmp_path: Path) -> None:
    out = _select_with_detail(tmp_path, {"status": 500, "body": {"error": "boom"}})
    card = html.unescape(_snaps(out)[-1]["in-card"])
    assert "2 of 4 verified" in card
    assert "Could not load this run's detail." in card
