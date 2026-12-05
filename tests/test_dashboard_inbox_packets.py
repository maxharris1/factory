"""inbox.json, one packet per ticket waiting on Max.

The file is written in the same all-or-nothing set as status.json and
tickets.json, built the same way in direct mode, and kept out of status.json
and the pages. Each packet's wait_key is the Inbox page's inWaitKey.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from lib.dashboard import INBOX, SNAPSHOT_FILES, collect_snapshot, snapshot_text, wait_key, write_snapshot_pages
from tests.test_dashboard import NOW, _fail_replacing, seeded
from tests.test_dashboard_direct import direct, state

ROOT = Path(__file__).resolve().parents[1]
INBOX_JS = ROOT / "lib" / "dashboard_static" / "js" / "inbox.js"
SENTINEL = "inbox-sentinel-" + "Qx7" * 6


def published(tmp_path: Path) -> tuple[dict, dict, dict]:
    db, log = seeded(tmp_path)
    out = tmp_path / "out"
    write_snapshot_pages(out, collect_snapshot(db, log, now=NOW))
    return tuple(json.loads((out / name).read_text(encoding="utf-8"))
                 for name in ("status.json", "tickets.json", "inbox.json"))


def test_inbox_json_is_written_with_the_snapshot_set(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    out = tmp_path / "out"
    paths = write_snapshot_pages(out, collect_snapshot(db, log, now=NOW))
    names = [path.name for path in paths]
    assert names[names.index("tickets.json") + 1] == "inbox.json"
    assert (out / "inbox.json").is_file()


def test_a_failed_inbox_json_rename_rolls_back_the_whole_set(tmp_path: Path, monkeypatch) -> None:
    db, log = seeded(tmp_path)
    snapshot = collect_snapshot(db, log, now=NOW)
    out = tmp_path / "out"
    out.mkdir()
    old = {"status.json": "old status", "index.html": "old index", "tickets.json": "old tickets",
           "inbox.json": "old inbox"}
    for name, text in old.items():
        (out / name).write_text(text, encoding="utf-8")
    _fail_replacing(monkeypatch, "inbox.json")
    with pytest.raises(OSError, match="disk full"):
        write_snapshot_pages(out, snapshot)
    assert {path.name: path.read_text(encoding="utf-8") for path in out.iterdir()} == old


def test_inbox_stays_out_of_status_json_and_the_pages(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    snapshot = collect_snapshot(db, log, now=NOW)
    snapshot[INBOX] = {"x#1": {"why": SENTINEL}}
    assert INBOX not in json.loads(snapshot_text(snapshot, "status.json"))
    for name in SNAPSHOT_FILES:
        if name != "inbox.json":
            assert SENTINEL not in snapshot_text(snapshot, name), name
    assert SENTINEL in snapshot_text(snapshot, "inbox.json")


def test_direct_mode_serves_the_same_inbox_json(tmp_path: Path) -> None:
    where = state(tmp_path)
    expected = snapshot_text(collect_snapshot(where.db, where.log, now=NOW), "inbox.json")
    assert direct(where).read("inbox.json") == expected.encode("utf-8")


def test_only_waiting_tickets_get_a_packet(tmp_path: Path) -> None:
    status, tickets, inbox = published(tmp_path)
    assert set(inbox["tickets"]) == {row["record"] for row in status["tickets"] if row["wait"]}
    assert set(inbox["tickets"]) == {"aut0-code/aut0#AUT-7", "maxharris1/tracy-harris-coaching#5"}
    assert set(inbox["tickets"]) <= set(tickets["tickets"])


def test_a_packet_carries_the_ref_fields_tracker_why_and_wait_key(tmp_path: Path) -> None:
    _, _, inbox = published(tmp_path)
    assert set(inbox) == {"schema", "generated_at_epoch", "tickets"}
    assert inbox["schema"] == 1
    assert inbox["generated_at_epoch"] == NOW
    assert inbox["tickets"] == {
        "aut0-code/aut0#AUT-7": {
            "wait_key": "stuck|stuck||job-timeout",
            "repo": "aut0-code/aut0",
            "ticket_id": "AUT-7",
            "tracker": "linear",
            "why": "stuck",
        },
        "maxharris1/tracy-harris-coaching#5": {
            "wait_key": "waiting-max|question||",
            "repo": "maxharris1/tracy-harris-coaching",
            "ticket_id": "5",
            "source": None,
            "pr": "5",
            "tracker": "github",
            "why": "question",
        },
    }


@pytest.mark.parametrize("state_, wait, expected", [
    ("awaiting-ok", {"why": "awaiting-ok", "comment_id": "4411", "detail": "visual-qa-review"},
     "awaiting-ok|awaiting-ok|4411|visual-qa-review"),
    ("waiting-max", {"why": "question", "comment_id": None, "detail": None}, "waiting-max|question||"),
    (None, {"why": "stuck", "comment_id": None, "detail": "job-timeout"}, "|stuck||job-timeout"),
])
def test_wait_key_matches_the_inbox_page_key(state_: str | None, wait: dict, expected: str) -> None:
    assert wait_key(state_, wait) == expected
    body = re.search(r"function inWaitKey\(t\) \{(.*?)\n  \}", INBOX_JS.read_text(encoding="utf-8"), re.S)
    assert body is not None
    assert "return [t.state, wait.why, wait.comment_id || '', wait.detail || ''].join('|');" in body.group(1)


def test_inbox_json_escapes_markup() -> None:
    snapshot = {"generated_at_epoch": NOW, INBOX: {"x#1": {"why": "stuck", "wait_key": "<b>&</b>"}}}
    raw = snapshot_text(snapshot, "inbox.json")
    assert not set("<>&") & set(raw)
    assert json.loads(raw)["tickets"]["x#1"]["wait_key"] == "<b>&</b>"


def test_two_builds_from_one_db_give_identical_inbox_json(tmp_path: Path) -> None:
    where = state(tmp_path)
    first, second = (
        snapshot_text(collect_snapshot(where.db, where.log, now=NOW), "inbox.json") for _ in range(2)
    )
    assert first == second
    assert json.loads(first)["tickets"]
    assert direct(where).read("inbox.json") == direct(where).read("inbox.json") == first.encode("utf-8")

