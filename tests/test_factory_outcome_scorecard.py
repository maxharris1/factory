from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from lib import eval_corpus, exposure
from scripts import factory_outcome_scorecard as scorecard

REPO = "acme/alpha"
HOUR = 3600.0
T0 = 1_700_000_000.0
END = T0 + 2 * 24 * HOUR
CUTOFF = END + HOUR
SINCE, UNTIL = eval_corpus._iso(T0 - HOUR), eval_corpus._iso(END)
H1, H2, H3, H4, H5 = ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "5" * 40)


def _detail(brief: str = "") -> str:
    return json.dumps({"routing": {"builder": "codex", "reviewer": "claude"}, "brief_text": brief})


def _job(db, jid: str, ticket: str, action: str, at: float, head: str | None = None, brief: str = "") -> None:
    attempt = db.execute("SELECT count(*) FROM jobs WHERE ticket_id = ? AND action = ?", (ticket, action)).fetchone()[0] + 1
    db.execute(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, 'done', ?, 'codex', ?, ?, ?)",
        (jid.encode().hex().rjust(32, "0"), REPO, ticket, action, at, attempt, _detail(brief), head),
    )


def _move(db, ticket: str, state: str, at: float) -> None:
    db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, ?, ?, ?)", (REPO, ticket, state, at))


def _verdict(db, ticket: str, comment: str, head: str, verdict: str, at: float, *, accepted: bool, handled: float | None) -> None:
    db.execute("INSERT INTO verdict_heads VALUES (?, ?, ?, ?, ?, 1, ?)", (REPO, ticket, comment, head, verdict, at))
    if accepted:
        db.execute("INSERT INTO ship_intents VALUES (?, ?, ?)", (REPO, ticket, comment))
    if handled is not None:
        db.execute("INSERT INTO handled_times VALUES (?, ?, ?, ?)", (REPO, ticket, comment, handled))


def _fixture(path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            """
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL);
            CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT, merged_head TEXT);
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT, ticket_id TEXT, action TEXT, state TEXT,
                               created_at REAL, recipient TEXT, attempt INTEGER, detail TEXT, head TEXT);
            CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, bot TEXT, harness TEXT, repo TEXT,
                                        started_at REAL, finished_at REAL, elapsed_seconds REAL,
                                        tokens_in INTEGER, tokens_cached INTEGER, tokens_out INTEGER,
                                        tokens_unknown INTEGER, cost_usd REAL, cost_estimated INTEGER);
            CREATE TABLE feeder_items (repo TEXT, issue TEXT, ticket_id TEXT, title TEXT, bug INTEGER,
                                       risk TEXT, state TEXT, issue_created_at REAL, seen_at REAL,
                                       pr_number TEXT, touches TEXT);
            CREATE TABLE verdict_heads (repo TEXT, ticket_id TEXT, comment_id TEXT, head TEXT,
                                        verdict TEXT, review_round INTEGER, posted_at REAL);
            CREATE TABLE ship_intents (repo TEXT, ticket_id TEXT, comment_id TEXT);
            CREATE TABLE handled_times (repo TEXT, ticket_id TEXT, comment_id TEXT, handled_at REAL);
            CREATE TABLE decisions (repo TEXT, ticket_id TEXT, answer_id TEXT, position INTEGER,
                                    question_id TEXT, question TEXT, options TEXT, choice TEXT,
                                    answerer TEXT, answered_at REAL, url TEXT);
            """
        )
        db.execute(exposure.DDL)
        feeder = "INSERT INTO feeder_items VALUES (?, ?, ?, 'feat: x', 0, 'low', ?, ?, ?, ?, '[]')"
        # PR 1: split parent, closed without delivering; its first verdict is on the first head.
        db.execute(feeder, (REPO, "101", "1", "split-parent", T0 - 60, T0, "1"))
        _move(db, "1", "building", T0)
        _job(db, "j1b", "1", "build", T0 + 10)
        _job(db, "j1r", "1", "review", T0 + 100, H1)
        _verdict(db, "1", "c1", H1, "REVISE", T0 + 200, accepted=False, handled=T0 + 210)
        _move(db, "1", "closed", T0 + 300)
        # PR 2: split part of #101; head changes before the verdict, then merges.
        db.execute(feeder, (REPO, "102", "2", "open", T0 + 250, T0 + 260, "2"))
        _move(db, "2", "building", T0 + 400)
        _job(db, "j2b", "2", "build", T0 + 410, brief="Split from #101")
        _job(db, "j2r1", "2", "review", T0 + 500, H2, brief="Split from #101")
        _job(db, "j2r2", "2", "review", T0 + 900, H3, brief="Split from #101")
        _verdict(db, "2", "c2", H3, "APPROVE", T0 + 1000, accepted=True, handled=T0 + 1010)
        _move(db, "2", "merged", T0 + 2000)
        # PR 3: its only timely verdict was never accepted (stale), so it has no timely verdict.
        db.execute(feeder, (REPO, "103", "3", "open", T0 + 3000, T0 + 3010, "3"))
        _move(db, "3", "building", T0 + 3100)
        _job(db, "j3b", "3", "build", T0 + 3110)
        _job(db, "j3r", "3", "review", T0 + 3200, H4)
        _verdict(db, "3", "c3", H4, "APPROVE", T0 + 3300, accepted=False, handled=T0 + 3310)
        # PR 4: started two hours before the cutoff, so both follow-ups are censored.
        db.execute(feeder, (REPO, "104", "4", "open", END - 2 * HOUR, END - 2 * HOUR, "4"))
        _move(db, "4", "building", END - HOUR)
        _job(db, "j4r", "4", "review", END - HOUR, H5)


def _build(path):
    return scorecard.build(path, [REPO], since=SINCE, until=UNTIL, cutoff=eval_corpus._iso(CUTOFF))


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "orch.db"
    _fixture(path)
    return path


def test_manifest_freezes_inputs_and_hash(snapshot):
    ledger = _build(snapshot)
    manifest = ledger["manifest"]
    assert manifest["source"]["file"] == "orch.db"
    assert len(manifest["source"]["sha256"]) == 64
    assert manifest["source"]["kind"] == "orch-snapshot"
    assert (manifest["clock"], manifest["since"], manifest["until"]) == (eval_corpus._iso(CUTOFF), SINCE, UNTIL)
    assert manifest["comparison_version"] == scorecard.COMPARISON_VERSION
    assert manifest["intake"]["rule"] == scorecard.INTAKE_RULE
    assert manifest["intake"]["prs"] == 4
    assert isinstance(manifest["exclusions"], list)
    unhashed = copy.deepcopy(ledger)
    claimed = unhashed["manifest"].pop("ledger_sha256")
    assert claimed == hashlib.sha256(scorecard._canonical(unhashed).encode()).hexdigest()
    assert _build(snapshot) == ledger
    with pytest.raises(scorecard.eval_report.EvalError):
        scorecard.build(snapshot, [REPO], since=SINCE, until=UNTIL, cutoff=eval_corpus._iso(T0))


def test_split_counts_once_for_delivery_and_per_pr_for_review(snapshot):
    ledger = _build(snapshot)
    initiatives = ledger["initiatives"]
    assert [row["initiative"].rsplit(":", 1)[-1] for row in initiatives] == ["101", "3", "4"]
    assert ledger["denominators"]["delivery"]["initiatives"] == 3
    assert [row["ticket"] for row in ledger["prs"]] == ["1", "2", "3", "4"]
    assert ledger["denominators"]["first_review"] == {
        "eligible": 3,
        "numerator": 1,
        "outcomes": {"censored": 1, "exact-head": 1, "head-changed": 1, "no-timely-verdict": 1},
    }
    assert ledger["denominators"]["merge"] == {"eligible": 3, "numerator": 1, "outcomes": {"censored": 1, "merged": 1, "not-merged": 2}}


def test_first_and_latest_head_reported_separately(snapshot):
    prs = {row["ticket"]: row for row in _build(snapshot)["prs"]}
    assert (prs["2"]["first_head"], prs["2"]["latest_head"], prs["2"]["submissions"]) == (H2, H3, 2)
    assert prs["2"]["first_review"] == "head-changed"
    assert prs["2"]["first_verdict"]["head"] == H3
    assert (prs["1"]["first_head"], prs["1"]["latest_head"]) == (H1, H1)
    assert prs["1"]["first_review"] == "exact-head"


def test_late_edit_stale_receipt_and_unfinished_followup_do_not_leak(snapshot, tmp_path):
    before = _build(snapshot)
    later = tmp_path / "later.db"
    shutil.copy(snapshot, later)
    after_cutoff = CUTOFF + 60
    with closing(sqlite3.connect(later)) as db, db:
        _job(db, "j3r2", "3", "review", after_cutoff, H1)
        _verdict(db, "4", "c4", H5, "APPROVE", CUTOFF - 30, accepted=True, handled=after_cutoff)
        _verdict(db, "3", "c3b", H4, "APPROVE", after_cutoff, accepted=True, handled=after_cutoff)
        db.execute("INSERT INTO ship_intents VALUES (?, '3', 'c3')", (REPO,))
        db.execute("UPDATE handled_times SET handled_at = ? WHERE comment_id = 'c3'", (after_cutoff,))
        _move(db, "3", "merged", after_cutoff)
        _move(db, "4", "merged", after_cutoff)
    after = _build(later)
    assert after["manifest"]["source"]["sha256"] != before["manifest"]["source"]["sha256"]
    for ledger in (before, after):
        del ledger["manifest"]["source"]["sha256"], ledger["manifest"]["ledger_sha256"]
    before["manifest"]["source"]["file"] = after["manifest"]["source"]["file"]
    assert after == before
    prs = {row["ticket"]: row for row in after["prs"]}
    assert (prs["3"]["first_review"], prs["3"]["merge"], prs["3"]["latest_head"]) == ("no-timely-verdict", "not-merged", H4)
    assert (prs["4"]["first_review"], prs["4"]["merge"]) == ("censored", "censored")
