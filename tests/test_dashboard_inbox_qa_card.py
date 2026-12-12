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
from tests.test_dashboard_inbox_packets import QA_RUN, REPO, WAITING, _ship_hold
from tests.test_dashboard_qa_run import QA_SESSION, SUMMARY_SESSIONS


def _snapshot(tmp_path: Path) -> dict:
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
    return collect_snapshot(db, tmp_path / "orch.log", now=NOW)


def test_tickets_json_matches_the_bytes_from_4ed347f7(tmp_path: Path) -> None:
    data = tickets_json(_snapshot(tmp_path)).encode()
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
