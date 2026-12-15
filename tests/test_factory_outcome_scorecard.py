from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from lib import disk_wake, eval_corpus, exposure, job_detail
from lib.schema import AUT0_REPO
from scripts import factory_outcome_scorecard as scorecard

REPO = "acme/alpha"
HOUR = 3600.0
T0 = 1_700_000_000.0
END = T0 + 2 * 24 * HOUR
CUTOFF = END + HOUR
MATURE = T0 + 10 * 86400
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


def _create_schema(db: sqlite3.Connection) -> None:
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


def _fixture(path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        _create_schema(db)
        feeder = "INSERT INTO feeder_items VALUES (?, ?, ?, 'feat: x', 0, 'low', ?, ?, ?, ?, '[]')"
        db.execute(feeder, (REPO, "101", "1", "split-parent", T0 - 60, T0, "1"))
        _move(db, "1", "building", T0)
        _job(db, "j1b", "1", "build", T0 + 10)
        _job(db, "j1r", "1", "review", T0 + 100, H1)
        _verdict(db, "1", "c1", H1, "REVISE", T0 + 200, accepted=False, handled=T0 + 210)
        _move(db, "1", "closed", T0 + 300)
        db.execute(feeder, (REPO, "102", "2", "open", T0 + 250, T0 + 260, "2"))
        _move(db, "2", "building", T0 + 400)
        _job(db, "j2b", "2", "build", T0 + 410, brief="Split from #101")
        _job(db, "j2r1", "2", "review", T0 + 500, H2, brief="Split from #101")
        _job(db, "j2r2", "2", "review", T0 + 900, H3, brief="Split from #101")
        _verdict(db, "2", "c2", H3, "APPROVE", T0 + 1000, accepted=True, handled=T0 + 1010)
        _move(db, "2", "merged", T0 + 2000)
        db.execute(feeder, (REPO, "103", "3", "open", T0 + 3000, T0 + 3010, "3"))
        _move(db, "3", "building", T0 + 3100)
        _job(db, "j3b", "3", "build", T0 + 3110)
        _job(db, "j3r", "3", "review", T0 + 3200, H4)
        _verdict(db, "3", "c3", H4, "APPROVE", T0 + 3300, accepted=False, handled=T0 + 3310)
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


def _edit(path, *statements) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        for sql, *params in statements:
            db.execute(sql, params)


def _units(path):
    return {row["initiative"].rsplit(":", 1)[-1]: row["work_keys"] for row in _build(path)["initiatives"]}


@pytest.fixture
def waiting_child(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        for table in ("jobs", "ticket_transitions", "verdict_heads", "ship_intents", "handled_times"):
            db.execute(f"DELETE FROM {table} WHERE ticket_id IN ('2', '3')")
        db.execute("DELETE FROM feeder_items WHERE issue = '103'")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_parent TEXT")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_origin TEXT")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_origin_at REAL")
        db.execute(
            "UPDATE feeder_items SET split_parent = '101', split_origin = '101', split_origin_at = seen_at,"
            " ticket_id = NULL, pr_number = NULL, state = 'eligible' WHERE issue = '102'"
        )
    return snapshot


def _assign_child(db, seen_at):
    db.execute(
        "UPDATE feeder_items SET ticket_id = '205', pr_number = '205', state = 'open', seen_at = ? WHERE issue = '102'",
        (seen_at,),
    )


@pytest.mark.parametrize("future_work", [False, True], ids=["assignment-only", "future-activity"])
def test_late_child_assignment_preserves_frozen_cohort(waiting_child, future_work):
    before = _build(waiting_child)
    assert [row["work_keys"] for row in before["initiatives"]] == [["1"], ["4"]]
    assert [row["ticket"] for row in before["prs"]] == ["1", "4"]
    with closing(sqlite3.connect(waiting_child)) as db, db:
        _assign_child(db, CUTOFF + 60)
        if future_work:
            _move(db, "205", "building", CUTOFF + 60)
            _job(db, "j205", "205", "build", CUTOFF + 60, brief="Split from #101")
    after = _build(waiting_child)
    assert after["initiatives"] == before["initiatives"]
    assert after["prs"] == before["prs"]
    assert after["manifest"]["intake"] == before["manifest"]["intake"]
    assert after["denominators"] == before["denominators"]
    assert after["metrics"] == before["metrics"]


def test_child_with_build_before_cutoff_replaces_parent_after_repoll(waiting_child):
    with closing(sqlite3.connect(waiting_child)) as db, db:
        _assign_child(db, T0 + 400)
        _job(db, "j205", "205", "build", T0 + 410)
    _edit(waiting_child, ("UPDATE feeder_items SET seen_at = ? WHERE issue = '102'", CUTOFF + 60))
    assert _units(waiting_child) == {"101": ["205"], "4": ["4"]}


def test_recorded_split_parent_groups_spilled_briefs(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_parent TEXT")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_origin TEXT")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_origin_at REAL")
        db.execute(
            "UPDATE feeder_items SET split_parent = '101', split_origin = '101', split_origin_at = seen_at"
            " WHERE ticket_id IN ('2', '3')"
        )
        db.execute("UPDATE jobs SET detail = ? WHERE ticket_id IN ('2', '3')", (job_detail.split(_detail("Split from #101"))[0],))
    units = _units(snapshot)
    assert units == {"101": ["2", "3"], "4": ["4"]}
    unchanged = snapshot.with_name("unchanged.db")
    shutil.copy(snapshot, unchanged)
    _edit(unchanged, ("UPDATE feeder_items SET seen_at = ? WHERE ticket_id = '3'", CUTOFF + 60))
    assert _units(unchanged) == units
    for parent in (None, "105"):
        edited = snapshot.with_name("edited.db")
        shutil.copy(snapshot, edited)
        _edit(edited, ("UPDATE feeder_items SET split_parent = ?, seen_at = ? WHERE ticket_id = '3'", parent, CUTOFF + 60))
        assert _units(edited) == units
    _edit(snapshot, ("UPDATE feeder_items SET issue_created_at = ? WHERE ticket_id = '3'", CUTOFF + 60))
    assert _units(snapshot) == {"101": ["2"], "3": ["3"], "4": ["4"]}


def test_split_links_and_parent_exclusion_hold_after_cutoff(snapshot, tmp_path):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_parent TEXT")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_origin TEXT")
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_origin_at REAL")
        db.execute("UPDATE feeder_items SET split_parent = '101', split_origin = '101', split_origin_at = seen_at WHERE ticket_id = '3'")
    units = _units(snapshot)
    assert units == {"101": ["2", "3"], "4": ["4"]}
    edits = {
        "late-first-link": (
            "UPDATE feeder_items SET split_parent = '101', split_origin = '101', split_origin_at = ?, seen_at = ?"
            " WHERE ticket_id = '4'", CUTOFF + 60, CUTOFF + 60,
        ),
        "parent-polled-later": ("UPDATE feeder_items SET seen_at = ? WHERE ticket_id = '1'", CUTOFF + 60),
    }
    for name, statement in edits.items():
        edited = tmp_path / f"{name}.db"
        shutil.copy(snapshot, edited)
        _edit(edited, statement)
        assert _units(edited) == units, name


def test_legacy_split_parent_counts_only_when_seen_by_cutoff(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("ALTER TABLE feeder_items ADD COLUMN split_parent TEXT")
        db.execute("UPDATE feeder_items SET split_parent = '101' WHERE ticket_id = '3'")
    assert _units(snapshot) == {"101": ["2", "3"], "4": ["4"]}
    _edit(snapshot, ("UPDATE feeder_items SET split_parent = '101', seen_at = ? WHERE ticket_id = '4'", CUTOFF + 60))
    assert _units(snapshot) == {"101": ["2", "3"], "4": ["4"]}


def test_operational_jobs_do_not_start_prs(snapshot):
    before = _build(snapshot)["denominators"]["merge"]
    request = disk_wake._request(REPO, "pc", "x", 3, 2, "test")
    _edit(snapshot, (
        "INSERT INTO jobs VALUES ('op', ?, ?, ?, 'done', ?, 'grok', 1, ?, NULL)",
        request.repo, request.ticket_id, request.action, T0, request.detail,
    ))
    ledger = _build(snapshot)
    assert [row["ticket"] for row in ledger["prs"]] == ["1", "2", "3", "4"]
    assert ledger["denominators"]["merge"] == before


def test_preserved_acceptance_time_bounds_first_review(snapshot, tmp_path):
    _edit(snapshot, (
        "CREATE TABLE verdict_acceptances (repo TEXT, ticket_id TEXT, comment_id TEXT, accepted_at REAL)",
    ))
    shipped = tmp_path / "shipped.db"
    shutil.copy(snapshot, shipped)
    _edit(
        shipped,
        ("INSERT INTO ship_intents VALUES (?, '3', 'c3')", REPO),
        ("INSERT INTO verdict_acceptances SELECT repo, ticket_id, comment_id, handled_at FROM handled_times WHERE comment_id = 'c3'",),
        ("DELETE FROM handled_times WHERE comment_id = 'c3'",),
    )
    first_review = _build(shipped)["denominators"]["first_review"]
    assert (first_review["numerator"], first_review["eligible"]) == (2, 3)

    late = tmp_path / "late.db"
    shutil.copy(snapshot, late)
    _edit(
        late,
        ("DROP TABLE handled_times",),
        ("INSERT INTO verdict_acceptances VALUES (?, '3', 'c3', ?)", REPO, CUTOFF + 60),
    )
    prs = {row["ticket"]: row for row in _build(late)["prs"]}
    assert prs["3"]["first_review"] == "no-timely-verdict"


def test_handoff_is_not_a_merge(snapshot):
    tables = ("ticket_transitions", "jobs", "feeder_items", "verdict_heads", "ship_intents", "handled_times")
    _edit(
        snapshot,
        *((f"UPDATE {table} SET repo = ?", AUT0_REPO) for table in tables),
        ("UPDATE ticket_transitions SET to_state = 'handed-off' WHERE to_state = 'merged'",),
    )
    ledger = scorecard.build(snapshot, [AUT0_REPO], since=SINCE, until=UNTIL, cutoff=eval_corpus._iso(CUTOFF))
    assert ledger["denominators"]["merge"]["numerator"] == 0


def test_pr_projects_found_without_delivery_units(snapshot):
    _edit(
        snapshot,
        *((f"DELETE FROM {table} WHERE ticket_id != '3'",) for table in ("ticket_transitions", "jobs", "feeder_items", "verdict_heads", "handled_times")),
        ("INSERT INTO ship_intents VALUES (?, '3', 'c3')", REPO),
        ("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '3', 'merged', ?)", REPO, END + 30),
    )
    cutoff = eval_corpus._iso(CUTOFF)
    every = scorecard.build(snapshot, None, since=SINCE, until=UNTIL, cutoff=cutoff)
    selected = scorecard.build(snapshot, [REPO], since=SINCE, until=UNTIL, cutoff=cutoff)
    assert every["prs"] == selected["prs"]
    assert every["denominators"]["first_review"] == selected["denominators"]["first_review"]
    assert every["denominators"]["first_review"]["eligible"] == 1


def test_abbreviated_verdict_head_matches_submission(snapshot):
    _edit(snapshot, ("UPDATE verdict_heads SET head = ? WHERE comment_id = 'c1'", H1[:7]))
    prs = {row["ticket"]: row for row in _build(snapshot)["prs"]}
    assert prs["1"]["first_review"] == "exact-head"


def _mature(path, maturity_seconds=7 * 86400):
    return scorecard.build(
        path, [REPO], since=SINCE, until=UNTIL, cutoff=eval_corpus._iso(MATURE), maturity_seconds=maturity_seconds,
    )


@pytest.fixture
def measured(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        _move(db, "3", "abandoned", T0 + 4000)
        db.execute("UPDATE feeder_items SET seen_at = ? WHERE ticket_id = '4'", (MATURE - HOUR,))
        db.execute("UPDATE verdict_heads SET review_round = 2 WHERE ticket_id = '2'")
        db.execute(
            "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, finished_at, elapsed_seconds, cost_usd) "
            "SELECT id, recipient, 'codex', repo, created_at, created_at + 10, 10, "
            "CASE WHEN ticket_id = '3' THEN 5 ELSE 1 END FROM jobs"
        )
    return snapshot


def test_metrics_include_unsuccessful_spend_and_censoring(measured):
    ledger = _mature(measured)
    metrics = ledger["metrics"]
    assert ledger["manifest"]["maturity_seconds"] == 7 * 86400
    assert ledger["denominators"]["delivery"]["by_status"] == {"verified": 1, "lost": 1, "pending": 1}
    delivery = metrics["verified_delivery"]
    assert (delivery["numerator"], delivery["denominator"], delivery["missing_reasons"]) == (1, 3, {"pending": 1})
    assert metrics["escaped_defects"]["denominator"] == 1
    time = metrics["time_to_delivery_seconds"]
    assert (time["value"], time["censored"], time["observed"]) == (1990, 2, 3)
    assert [row["duration_seconds"] for row in ledger["initiatives"]] == [1990, 890, MATURE - END + HOUR]
    assert metrics["review_rounds"]["known_total"] == 3
    assert metrics["review_rounds"]["observed"] == 2
    assert metrics["retries"]["value"] == 1
    for name, total in (("cost_usd", 16), ("active_seconds", 80)):
        metric = metrics[name]
        assert (metric["known_total"], metric["value"], metric["per_verified"]) == (total, total, total)
        assert (metric["observed"], metric["expected"], metric["missing"]) == (8, 8, 0)


def test_missing_inputs_quantified_per_metric(measured):
    _edit(
        measured,
        ("UPDATE job_telemetry SET cost_usd = NULL WHERE started_at = ?", T0 + 3110),
        ("UPDATE jobs SET attempt = NULL WHERE ticket_id = '4'",),
        ("DROP TABLE decisions",),
    )
    metrics = _mature(measured)["metrics"]
    assert (metrics["cost_usd"]["known_total"], metrics["cost_usd"]["missing"]) == (11, 1)
    assert metrics["cost_usd"]["per_verified"] is metrics["cost_usd"]["value"] is None
    assert metrics["active_seconds"]["per_verified"] == 80
    assert metrics["retries"]["missing"] == 1
    assert metrics["human_interventions"]["missing"] == 3
    assert metrics["human_interventions"]["value"] is None
    assert metrics["review_rounds"]["missing"] == 2
    for metric in metrics.values():
        assert metric["expected"] == metric["observed"] + metric["missing"]
        assert sum(metric["missing_reasons"].values()) == metric["missing"]

    _edit(measured, ("UPDATE job_telemetry SET finished_at = ? WHERE started_at = ?", MATURE + 1, T0 + 10))
    later = _mature(measured)["metrics"]
    assert (later["active_seconds"]["known_total"], later["active_seconds"]["missing"]) == (70, 1)
    assert later["active_seconds"]["per_verified"] is None
    assert later["cost_usd"]["missing"] == 2


def test_no_inference_from_authorship_comment_length_or_merge(snapshot):
    _edit(
        snapshot,
        ("ALTER TABLE jobs ADD COLUMN author TEXT DEFAULT 'owner'",),
        ("ALTER TABLE jobs ADD COLUMN rendered_bytes INTEGER DEFAULT 123456",),
        ("ALTER TABLE jobs ADD COLUMN estimated_tokens INTEGER DEFAULT 5000",),
    )
    metrics = _mature(snapshot)["metrics"]
    assert metrics["verified_delivery"]["numerator"] == 0
    assert metrics["verified_delivery"]["missing_reasons"] == {"unadjudicated": 1, "pending": 2}
    assert metrics["time_to_delivery_seconds"]["value"] is None
    assert metrics["time_to_delivery_seconds"]["censored"] == 3
    assert metrics["cost_usd"]["known_total"] is None
    assert metrics["cost_usd"]["missing"] == 8
    assert metrics["human_interventions"]["value"] == 0


def test_unique_recorded_human_interventions(measured):
    with closing(sqlite3.connect(measured)) as db, db:
        db.executemany(
            "INSERT INTO decisions (repo, ticket_id, question_id, position, answerer, answered_at) "
            "VALUES (?, ?, 'q', ?, ?, ?)",
            [(REPO, "2", 1, "Alice", T0 + 50)] * 2 + [
                (REPO, "2", 2, "claude-bot", T0 + 60),
                (REPO, "2", 3, "Alice", MATURE + 1),
                (REPO, "3", 1, "Alice", T0 + 3500),
            ],
        )
    assert _mature(measured)["metrics"]["human_interventions"]["value"] == 2
    _edit(measured, ("UPDATE decisions SET answerer = NULL WHERE ticket_id = '3'",))
    human = _mature(measured)["metrics"]["human_interventions"]
    assert (human["known_total"], human["missing"], human["value"]) == (1, 1, None)
    _edit(measured, ("UPDATE decisions SET answered_at = NULL WHERE position = 3",))
    partial = _mature(measured)["metrics"]["human_interventions"]
    assert (partial["known_total"], partial["missing"]) == (1, 2)


def test_mature_escape_and_no_verified_denominator(measured):
    _edit(
        measured,
        ("CREATE TABLE shipped_outcomes (repo TEXT, ticket_id TEXT, revert INTEGER, recorded_at REAL)",),
        ("INSERT INTO shipped_outcomes VALUES (?, '2', 1, ?)", REPO, T0 + 5000),
    )
    early = _mature(measured, maturity_seconds=11 * 86400)["metrics"]
    assert early["escaped_defects"]["missing_reasons"]["immature-escape"] == 1
    assert early["escaped_defects"]["value"] is None
    mature = _mature(measured)["metrics"]
    assert mature["escaped_defects"]["value"] == 1
    assert mature["verified_delivery"]["numerator"] == 0
    assert mature["cost_usd"]["value"] == 16
    assert mature["cost_usd"]["per_verified"] is mature["active_seconds"]["per_verified"] is None


def test_secondary_usage_and_estimates_require_complete_dated_inputs(measured):
    _edit(
        measured,
        ("ALTER TABLE job_telemetry ADD COLUMN parent_job_id TEXT",),
        ("INSERT INTO job_telemetry (job_id, parent_job_id, started_at, finished_at, elapsed_seconds, cost_usd) "
         "SELECT 'helper', id, created_at, created_at + 5, 5, 2 FROM jobs WHERE ticket_id = '4'",),
        ("UPDATE job_telemetry SET cost_usd = NULL, tokens_in = 1000000, tokens_cached = 0, tokens_out = 0 "
         "WHERE started_at = ?", T0 + 10),
    )
    metrics = _mature(measured)["metrics"]
    assert metrics["cost_usd"]["estimated_attempts"] == 1
    assert metrics["cost_usd"]["per_verified"] == 19.5
    assert metrics["active_seconds"]["per_verified"] == 85
    _edit(
        measured,
        ("UPDATE job_telemetry SET tokens_out = NULL WHERE started_at = ?", T0 + 10),
        ("UPDATE job_telemetry SET finished_at = NULL, started_at = NULL WHERE job_id = 'helper'",),
    )
    partial = _mature(measured)["metrics"]
    assert (partial["cost_usd"]["known_total"], partial["cost_usd"]["missing"]) == (15, 2)
    assert (partial["active_seconds"]["known_total"], partial["active_seconds"]["missing"]) == (80, 1)


def test_delivery_requires_observation_through_declared_maturity(measured):
    _edit(measured, ("UPDATE feeder_items SET seen_at = ? WHERE ticket_id = '4'", T0 + 8 * 86400))
    assert _mature(measured)["metrics"]["verified_delivery"]["numerator"] == 1
    longer = _mature(measured, maturity_seconds=9 * 86400)
    assert longer["metrics"]["verified_delivery"]["numerator"] == 0
    assert longer["metrics"]["escaped_defects"]["denominator"] == 0
    assert longer["metrics"]["cost_usd"]["per_verified"] is None


def test_delivery_median_unreached_and_tied_censoring(measured):
    _edit(measured, ("UPDATE ticket_transitions SET at = ? WHERE to_state = 'abandoned'", T0 + 5100))
    time = _mature(measured)["metrics"]["time_to_delivery_seconds"]
    assert (time["value"], time["events"], time["censored"]) == (None, 1, 2)


def test_ratios_divide_all_usage_by_verified_results_only(measured):
    with closing(sqlite3.connect(measured)) as db, db:
        _move(db, "4", "merged", END - 30)
    metrics = _mature(measured)["metrics"]
    assert metrics["verified_delivery"]["numerator"] == 2
    assert metrics["cost_usd"]["per_verified"] == 8
    assert metrics["active_seconds"]["per_verified"] == 40


def test_undated_attempt_cannot_make_usage_look_complete(measured):
    _edit(measured, ("UPDATE jobs SET created_at = NULL WHERE ticket_id = '4'",))
    metrics = _mature(measured)["metrics"]
    assert (metrics["cost_usd"]["known_total"], metrics["cost_usd"]["missing"]) == (15, 1)
    assert metrics["retries"]["missing"] == 1
    assert metrics["time_to_delivery_seconds"]["missing"] == 1
    assert metrics["active_seconds"]["per_verified"] is None


def test_missing_head_keeps_rounds_and_late_receipt_does_not_inflate_them(measured):
    with closing(sqlite3.connect(measured)) as db, db:
        _verdict(db, "1", "late", H1, "REVISE", T0 + 120, accepted=False, handled=MATURE + 1)
        db.execute("UPDATE verdict_heads SET head = NULL, review_round = NULL WHERE ticket_id = '1'")
    ledger = _mature(measured)
    assert ledger["prs"][0]["first_review"] == "unknown"
    assert ledger["metrics"]["review_rounds"]["known_total"] == 3


def test_ledger_and_summary_carry_denominators_case_mix_and_links(measured):
    _edit(
        measured,
        ("UPDATE feeder_items SET title = 'SECRET_TITLE_DO_NOT_LEAK', bug = 1, risk = 'high' WHERE ticket_id = '3'",),
        (
            "INSERT INTO decisions (repo, ticket_id, question_id, position, question, answerer, answered_at) "
            "VALUES (?, '2', 'q1', 1, 'SECRET_DECISION_BODY', 'Alice', ?)",
            REPO,
            T0 + 60,
        ),
    )
    ledger = _mature(measured)
    raw_json = scorecard.render_json(ledger)
    summary = scorecard.render_text(ledger)

    assert json.loads(raw_json) == ledger
    assert "SECRET_TITLE_DO_NOT_LEAK" not in raw_json
    assert "SECRET_TITLE_DO_NOT_LEAK" not in summary
    assert "SECRET_DECISION_BODY" not in raw_json
    assert "SECRET_DECISION_BODY" not in summary

    case_mix = ledger["case_mix"]
    assert case_mix["initiatives"] == 3
    assert case_mix["by_risk"] == {"high": 1, "low": 2}
    assert case_mix["by_task_class"] == {"bug-fix": 1, "feature": 2}
    assert case_mix["strata"] == [
        {"risk": "high", "task_class": "bug-fix", "initiatives": 1},
        {"risk": "low", "task_class": "feature", "initiatives": 2},
    ]

    initiatives = {row["initiative"].rsplit(":", 1)[-1]: row for row in ledger["initiatives"]}
    assert f"https://github.com/{REPO}/issues/101" in initiatives["101"]["links"]
    assert f"https://github.com/{REPO}/pull/1" in initiatives["101"]["links"]
    assert f"https://github.com/{REPO}/pull/2" in initiatives["101"]["links"]
    assert initiatives["3"]["links"] == [f"https://github.com/{REPO}/pull/3"]

    metrics = ledger["metrics"]
    for name in ("verified_delivery", "escaped_defects"):
        interval = metrics[name]["interval"]
        assert interval is not None
        assert interval["method"] == "wilson"
        assert 0.0 <= interval["low"] <= metrics[name]["value"] <= interval["high"] <= 1.0
    for name in ("first_review_exact_head", "merge_within_followup"):
        interval = metrics[name]["interval"]
        assert interval is not None
        assert interval["method"] == "cluster-robust-normal"
        assert interval["cluster_unit"] == "initiative"
        assert metrics[name]["denominator"] == 4
        assert interval["clusters"] == 3
        assert 0.0 <= interval["low"] <= metrics[name]["value"] <= interval["high"] <= 1.0
    for name in ("cost_usd", "active_seconds"):
        interval = metrics[name]["interval"]
        assert interval is not None
        assert interval["method"] == "cluster-robust-normal"
        assert interval["cluster_unit"] == "initiative"
        assert interval["clusters"] == 3
        assert 0.0 <= interval["low"] <= metrics[name]["per_verified"] <= interval["high"]

    assert "Denominators" in summary
    assert "Case mix" in summary
    assert "Bot labels" in summary
    assert "Executed models" in summary
    assert "Comparison" in summary
    assert f"https://github.com/{REPO}/pull/2" in summary
    assert f"https://github.com/{REPO}/issues/101" in summary


def test_models_distinct_from_bot_labels(measured):
    with closing(sqlite3.connect(measured)) as db, db:
        db.execute("UPDATE jobs SET recipient = 'claude-bot' WHERE ticket_id = '3'")
        db.execute("UPDATE jobs SET recipient = 'cursor-bot' WHERE ticket_id = '4'")
        jobs = dict(db.execute("SELECT ticket_id || ':' || action || ':' || attempt, id FROM jobs"))
        exp_insert = (
            "INSERT INTO job_exposure "
            "(job_id, model, cli_version, brief_sha256, skill_paths, host, factory_revision, recorded_at, effort, harness) "
            "VALUES (?, ?, '1.0.0', 'abc', '[]', 'h', 'rev', ?, 'high', ?)"
        )
        db.execute(exp_insert, (jobs["1:build:1"], "gpt-5.4", T0 + 15, "codex"))
        db.execute(exp_insert, (jobs["2:build:1"], "claude-sonnet-4-5", T0 + 415, "cursor"))
        db.execute(exp_insert, (jobs["3:build:1"], "claude-opus-4-6", T0 + 3115, "claude"))
        db.execute(exp_insert, (jobs["3:review:1"], "gpt-5.4", MATURE + 60, "codex"))
        db.execute(
            "INSERT INTO job_exposure "
            "(job_id, model, cli_version, brief_sha256, skill_paths, host, factory_revision, recorded_at, effort, harness) "
            "VALUES (?, 'gemini-2.5-pro', '1.0.0', 'abc', '[]', 'h', 'rev', '', 'high', 'gemini')",
            (jobs["4:review:1"],),
        )
    ledger = _mature(measured)
    executions = ledger["executions"]
    assert executions["bot_labels"]["counts"] == {"claude-bot": 2, "codex": 5, "cursor-bot": 1}
    assert executions["models"]["counts"] == {"claude-opus-4-6": 1, "claude-sonnet-4-5": 1, "gpt-5.4": 1}
    assert executions["models"]["observed"] == 3
    assert executions["models"]["missing"] == 5
    assert executions["models"]["missing_reasons"] == {"exposure": 5}
    assert "claude-bot" not in executions["models"]["counts"]
    assert "cursor-bot" not in executions["models"]["counts"]
    assert "codex" not in executions["models"]["counts"]
    assert "gemini-2.5-pro" not in executions["models"]["counts"]

    pairs = {(row["bot_label"], row["executed_model"]): row["attempts"] for row in executions["by_bot_and_model"]}
    assert pairs[("codex", "gpt-5.4")] == 1
    assert pairs[("codex", "claude-sonnet-4-5")] == 1
    assert pairs[("codex", "unknown")] == 3
    assert pairs[("claude-bot", "claude-opus-4-6")] == 1
    assert pairs[("claude-bot", "unknown")] == 1
    assert pairs[("cursor-bot", "unknown")] == 1

    initiatives = {row["initiative"].rsplit(":", 1)[-1]: row for row in ledger["initiatives"]}
    assert initiatives["3"]["bot_labels"] == {"claude-bot": 2}
    assert initiatives["3"]["model_executions"] == {"claude-opus-4-6": 1}
    assert initiatives["4"]["bot_labels"] == {"cursor-bot": 1}
    assert initiatives["4"]["model_executions"] == {}

    summary = scorecard.render_text(ledger)
    assert "claude-bot" in summary
    assert "claude-opus-4-6" in summary
    assert "claude-sonnet-4-5" in summary


def _populate_cohort_window(
    path,
    *,
    prior_specs: list[tuple[str, int, bool]],
    current_specs: list[tuple[str, int, bool]],
) -> tuple[str, str, str]:
    span = 2 * 24 * HOUR
    prior_start = T0 - span
    cur_start = T0
    cur_end = T0 + span
    cutoff = cur_end + 10 * 86400
    with closing(sqlite3.connect(path)) as db, db:
        _create_schema(db)
        idx = 1
        for base_at, specs in ((prior_start, prior_specs), (cur_start, current_specs)):
            for offset, (risk, bug, merged) in enumerate(specs):
                at = base_at + 600 + offset * 60
                tid = str(idx)
                issue = str(1000 + idx)
                db.execute(
                    "INSERT INTO feeder_items VALUES (?, ?, ?, 'work', ?, ?, 'open', ?, ?, ?, '[]')",
                    (REPO, issue, tid, bug, risk, at - 30, at, tid),
                )
                _move(db, tid, "building", at)
                _job(db, f"jb{idx}", tid, "build", at + 10)
                if merged:
                    _move(db, tid, "merged", at + 100)
                else:
                    _move(db, tid, "abandoned", at + 100)
                idx += 1
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '9999', NULL, 'obs', 0, 'low', 'eligible', ?, ?, NULL, '[]')",
            (REPO, cur_start, cutoff - 60),
        )
    return eval_corpus._iso(cur_start), eval_corpus._iso(cur_end), eval_corpus._iso(cutoff)


def test_sparse_or_disjoint_cohorts_hold_conclusion(tmp_path):
    sparse_db = tmp_path / "sparse.db"
    since, until, cutoff = _populate_cohort_window(
        sparse_db,
        prior_specs=[("low", 0, True)] * 4,
        current_specs=[("low", 0, True)] * 4,
    )
    sparse = scorecard.build(sparse_db, [REPO], since=since, until=until, cutoff=cutoff)
    comp = sparse["comparison"]
    assert comp["status"] == "held"
    assert "sparse-cohort" in comp["held_reasons"]
    assert comp["metrics"]["verified_delivery"]["status"] == "held"
    assert comp["metrics"]["verified_delivery"]["delta"] is None
    assert comp["metrics"]["verified_delivery"]["interval"] is None
    assert "held" in scorecard.render_text(sparse).lower()

    disjoint_db = tmp_path / "disjoint.db"
    since, until, cutoff = _populate_cohort_window(
        disjoint_db,
        prior_specs=[("low", 0, True)] * 12,
        current_specs=[("high", 1, True)] * 12,
    )
    disjoint = scorecard.build(disjoint_db, [REPO], since=since, until=until, cutoff=cutoff)
    comp = disjoint["comparison"]
    assert comp["status"] == "held"
    assert "disjoint-strata" in comp["held_reasons"]
    assert comp["matched_strata"] == []
    assert len(comp["unmatched_strata"]) == 2
    assert comp["metrics"]["verified_delivery"]["status"] == "held"
    assert comp["metrics"]["verified_delivery"]["delta"] is None

    paired_db = tmp_path / "paired.db"
    since, until, cutoff = _populate_cohort_window(
        paired_db,
        prior_specs=[("low", 0, True)] * 6 + [("low", 0, False)] * 4 + [("high", 1, True)] * 2 + [("high", 1, False)] * 2,
        current_specs=[("low", 0, True)] * 9 + [("low", 0, False)] * 1 + [("high", 1, True)] * 3 + [("high", 1, False)] * 1,
    )
    paired = scorecard.build(paired_db, [REPO], since=since, until=until, cutoff=cutoff)
    comp = paired["comparison"]
    assert comp["status"] == "measured"
    assert comp["held_reasons"] == []
    assert len(comp["matched_strata"]) == 2
    vd = comp["metrics"]["verified_delivery"]
    assert vd["status"] == "measured"
    assert vd["delta"] is not None and vd["delta"] > 0
    assert vd["interval"] is not None
    assert vd["interval"]["low"] <= vd["delta"] <= vd["interval"]["high"]


def test_github_only_replay_leaves_unsupported_unknown(tmp_path):
    gh_db = tmp_path / "github_only.db"
    with closing(sqlite3.connect(gh_db)) as db, db:
        db.executescript(
            """
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL);
            CREATE TABLE feeder_items (repo TEXT, issue TEXT, ticket_id TEXT, title TEXT, bug INTEGER,
                                       risk TEXT, state TEXT, issue_created_at REAL, seen_at REAL,
                                       pr_number TEXT, touches TEXT);
            CREATE TABLE verdict_heads (repo TEXT, ticket_id TEXT, comment_id TEXT, head TEXT,
                                        verdict TEXT, review_round INTEGER, posted_at REAL);
            CREATE TABLE ship_intents (repo TEXT, ticket_id TEXT, comment_id TEXT);
            CREATE TABLE handled_times (repo TEXT, ticket_id TEXT, comment_id TEXT, handled_at REAL);
            """
        )
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '101', '1', 'feat: gh', 0, 'low', 'open', ?, ?, '1', '[]')",
            (REPO, T0 - 60, T0),
        )
        _move(db, "1", "building", T0)
        _verdict(db, "1", "c1", H1, "APPROVE", T0 + 200, accepted=True, handled=T0 + 210)
        _move(db, "1", "merged", T0 + 1000)
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '102', '2', 'fix: gh', 1, 'high', 'open', ?, ?, '2', '[]')",
            (REPO, T0 + 500, MATURE - HOUR),
        )
        _move(db, "2", "building", T0 + 600)
        _move(db, "2", "abandoned", T0 + 1200)

    ledger = scorecard.build(gh_db, [REPO], since=SINCE, until=UNTIL, cutoff=eval_corpus._iso(MATURE))
    assert ledger["manifest"]["source"]["kind"] == "github-replay"
    assert ledger["manifest"]["intake"]["rule"] == scorecard.REPLAY_INTAKE_RULE
    assert ledger["denominators"]["delivery"]["initiatives"] == 2
    assert ledger["denominators"]["merge"] == {"eligible": 2, "numerator": 1, "outcomes": {"merged": 1, "not-merged": 1}}

    metrics = ledger["metrics"]
    assert metrics["verified_delivery"]["status"] == "measured"
    assert metrics["verified_delivery"]["numerator"] == 1
    assert metrics["merge_within_followup"]["status"] == "measured"
    assert metrics["review_rounds"]["known_total"] == 1

    for unsupported in (
        "first_review_exact_head",
        "time_to_delivery_seconds",
        "retries",
        "human_interventions",
        "cost_usd",
        "active_seconds",
    ):
        metric = metrics[unsupported]
        assert metric["status"] == "unknown", unsupported
        assert metric["value"] is None, unsupported
        assert metric["missing"] == 2, unsupported
        assert metric["missing_reasons"] == {"source": 2}, unsupported
        assert metric["expected"] == metric["observed"] + metric["missing"]

    assert ledger["executions"]["status"] == "unknown"
    assert ledger["executions"]["bot_labels"]["status"] == "unknown"
    assert ledger["executions"]["bot_labels"]["missing_reasons"] == {"source": 2}
    assert ledger["executions"]["models"]["status"] == "unknown"
    assert ledger["executions"]["models"]["missing_reasons"] == {"source": 2}

    summary = scorecard.render_text(ledger)
    assert "github-replay" in summary
    assert "unknown" in summary


def test_cluster_robust_interval_reflects_initiative_clusters():
    single = scorecard._cluster_ratio_interval([(1.0, 1.0), (0.0, 1.0)], upper=1.0)
    replicated = scorecard._cluster_ratio_interval([(5.0, 5.0), (0.0, 5.0)], upper=1.0)
    assert single is not None and replicated is not None
    assert single["clusters"] == replicated["clusters"] == 2
    assert single["standard_error"] == replicated["standard_error"]
    assert (single["low"], single["high"]) == (replicated["low"], replicated["high"])
    assert scorecard._cluster_ratio_interval([(3.0, 4.0)], upper=1.0) is None


def test_cli_format_text_and_json_and_no_prior_window(measured, capsys):
    cutoff = eval_corpus._iso(MATURE)
    assert scorecard.main(["--db", str(measured), "--project", REPO, "--cutoff", cutoff, "--format", "json"]) == 0
    json_out = capsys.readouterr().out
    parsed = json.loads(json_out)
    assert parsed["comparison"]["status"] == "held"
    assert parsed["comparison"]["held_reasons"] == ["no-prior-window"]

    assert scorecard.main(["--db", str(measured), "--project", REPO, "--cutoff", cutoff, "--format", "text"]) == 0
    text_out = capsys.readouterr().out
    assert "Factory Outcome Scorecard" in text_out
    assert "no-prior-window" in text_out
    assert f"https://github.com/{REPO}/pull/1" in text_out


def test_github_only_replay_requires_start_evidence_and_describes_intake(tmp_path):
    merge_only = tmp_path / "merge_only.db"
    with closing(sqlite3.connect(merge_only)) as db, db:
        db.execute(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL)"
        )
        _move(db, "1", "merged", T0 + 1000)
        _move(db, "2", "abandoned", T0 + 1200)
        _move(db, "3", "intake", T0 + 1300)
        _move(db, "3", "merged", T0 + 1400)
    ledger = _build(merge_only)
    assert ledger["manifest"]["source"]["kind"] == "github-replay"
    assert ledger["manifest"]["intake"]["rule"] == scorecard.REPLAY_INTAKE_RULE
    assert ledger["manifest"]["intake"]["rule"] != scorecard.INTAKE_RULE
    assert [p["start_at"] for p in ledger["prs"]] == [None, None, None]
    assert [p["merge"] for p in ledger["prs"]] == ["unknown", "unknown", "unknown"]
    assert ledger["denominators"]["merge"] == {"eligible": 0, "numerator": 0, "outcomes": {"unknown": 3}}
    merge_metric = ledger["metrics"]["merge_within_followup"]
    assert merge_metric["status"] == "unknown"
    assert merge_metric["value"] is None
    assert (merge_metric["denominator"], merge_metric["observed"], merge_metric["missing"]) == (0, 0, 3)
    assert merge_metric["missing_reasons"] == {"unknown": 3}

    mixed = tmp_path / "mixed_replay.db"
    with closing(sqlite3.connect(mixed)) as db, db:
        db.execute(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL)"
        )
        _move(db, "1", "building", T0 + 100)
        _move(db, "1", "merged", T0 + 1000)
        _move(db, "2", "merged", T0 + 2000)
    mixed_ledger = _build(mixed)
    assert mixed_ledger["denominators"]["merge"] == {"eligible": 1, "numerator": 1, "outcomes": {"merged": 1, "unknown": 1}}
    mm = mixed_ledger["metrics"]["merge_within_followup"]
    assert (mm["status"], mm["value"], mm["numerator"], mm["denominator"]) == ("measured", 1.0, 1, 1)
    assert (mm["observed"], mm["expected"], mm["missing"], mm["missing_reasons"]) == (1, 2, 1, {"unknown": 1})


def test_github_only_replay_ship_and_non_start_histories_stay_unknown(tmp_path):
    ship_only_sequences = [
        ("1", [("merge-queue", 10), ("updating", 100), ("merged", 1000)]),
        ("2", [("merge-queue", 10), ("waiting-external", 100), ("merged", 1000)]),
        ("3", [("updating", 100), ("merged", 1000)]),
        ("4", [("waiting-external", 100), ("merged", 1000)]),
        ("5", [("awaiting-ok", 10), ("ship", 50), ("handed-off", 100), ("merged", 1000)]),
        ("6", [("merge-queue", 10), ("building", 100), ("merged", 1000)]),
        ("7", [("awaiting-ok", 10), ("building", 100), ("merged", 1000)]),
        ("8", [("waiting-max", 10), ("building", 100), ("merged", 1000)]),
        ("9", [("review", 100), ("merged", 1000)]),
        ("10", [("fixing", 100), ("merged", 1000)]),
        ("11", [("stuck", 100), ("merged", 1000)]),
        ("12", [("capped", 100), ("merged", 1000)]),
        ("13", [("blocked", 100), ("merged", 1000)]),
        ("14", [("plan-check", 100), ("merged", 1000)]),
        ("15", [("future-state", 100), ("merged", 1000)]),
    ]
    ship_only = tmp_path / "ship_only.db"
    with closing(sqlite3.connect(ship_only)) as db, db:
        db.execute(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL)"
        )
        for ticket, moves in ship_only_sequences:
            for state, offset in moves:
                _move(db, ticket, state, T0 + offset)
    ledger = _build(ship_only)
    n = len(ship_only_sequences)
    assert all(p["start_at"] is None and p["merge"] == "unknown" for p in ledger["prs"])
    assert ledger["denominators"]["merge"] == {"eligible": 0, "numerator": 0, "outcomes": {"unknown": n}}
    mm = ledger["metrics"]["merge_within_followup"]
    assert (mm["status"], mm["value"], mm["numerator"], mm["denominator"]) == ("unknown", None, 0, 0)
    assert (mm["observed"], mm["expected"], mm["missing"], mm["missing_reasons"]) == (0, n, n, {"unknown": n})
    assert "merge_within_followup: unknown [unknown]" in scorecard.render_text(ledger)

    mixed = tmp_path / "ship_and_started.db"
    with closing(sqlite3.connect(mixed)) as db, db:
        db.execute(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL)"
        )
        for state, offset in [
            ("intake", 10), ("questions", 20), ("waiting-max", 30), ("planning", 40),
            ("plan-check", 50), ("building", 60), ("merge-queue", 70), ("updating", 80), ("merged", 1000),
        ]:
            _move(db, "1", state, T0 + offset)
        for state, offset in [("intake", 10), ("building", 50), ("abandoned", 1000)]:
            _move(db, "2", state, T0 + offset)
        for state, offset in [("merge-queue", 10), ("updating", 100), ("merged", 1000)]:
            _move(db, "3", state, T0 + offset)
        for state, offset in [("merge-queue", 10), ("waiting-external", 100), ("merged", 1000)]:
            _move(db, "4", state, T0 + offset)
    mixed_ledger = _build(mixed)
    prs = {p["ticket"]: p for p in mixed_ledger["prs"]}
    assert (prs["1"]["start_at"], prs["1"]["merge"]) == (T0 + 40, "merged")
    assert (prs["2"]["start_at"], prs["2"]["merge"]) == (T0 + 50, "not-merged")
    assert (prs["3"]["start_at"], prs["3"]["merge"]) == (None, "unknown")
    assert (prs["4"]["start_at"], prs["4"]["merge"]) == (None, "unknown")
    assert mixed_ledger["denominators"]["merge"] == {
        "eligible": 2, "numerator": 1, "outcomes": {"merged": 1, "not-merged": 1, "unknown": 2},
    }
    mm2 = mixed_ledger["metrics"]["merge_within_followup"]
    assert (mm2["status"], mm2["value"], mm2["numerator"], mm2["denominator"]) == ("measured", 0.5, 1, 2)
    assert (mm2["observed"], mm2["expected"], mm2["missing"], mm2["missing_reasons"]) == (2, 4, 2, {"unknown": 2})


def test_missing_verdict_or_transition_tables_leave_pr_rates_unknown(snapshot):
    _edit(snapshot, ("DROP TABLE verdict_heads",), ("DROP TABLE ticket_transitions",))
    ledger = _build(snapshot)
    assert ledger["denominators"]["first_review"] == {"eligible": 0, "numerator": 0, "outcomes": {"unknown": 4}}
    assert ledger["denominators"]["merge"] == {"eligible": 0, "numerator": 0, "outcomes": {"unknown": 4}}
    for name in ("first_review_exact_head", "merge_within_followup"):
        metric = ledger["metrics"][name]
        assert (metric["status"], metric["value"], metric["denominator"]) == ("unknown", None, 0)
        assert metric["missing_reasons"] == {"source": 4}


def test_matched_cohort_lacking_observed_outcomes_holds_conclusion(tmp_path):
    db_path = tmp_path / "pending_matched.db"
    low = [("low", 0, True)] * 10
    since, until, cutoff = _populate_cohort_window(
        db_path, prior_specs=low, current_specs=low + [("high", 1, True)],
    )
    _edit(
        db_path,
        ("DELETE FROM ticket_transitions WHERE to_state = 'merged' AND CAST(ticket_id AS INTEGER) BETWEEN 11 AND 20",),
    )
    ledger = scorecard.build(db_path, [REPO], since=since, until=until, cutoff=cutoff)
    assert len(ledger["initiatives"]) == 11
    assert ledger["denominators"]["delivery"]["by_status"] == {"pending": 10, "verified": 1}
    comp = ledger["comparison"]
    assert comp["status"] == "held"
    assert comp["held_reasons"]
    vd = comp["metrics"]["verified_delivery"]
    assert vd["status"] == "held"
    assert vd["delta"] is None
    assert vd["interval"] is None

    partial_db = tmp_path / "partial_pending.db"
    since2, until2, cutoff2 = _populate_cohort_window(
        partial_db, prior_specs=low, current_specs=low,
    )
    _edit(
        partial_db,
        ("DELETE FROM ticket_transitions WHERE to_state = 'merged' AND CAST(ticket_id AS INTEGER) BETWEEN 12 AND 20",),
    )
    partial = scorecard.build(partial_db, [REPO], since=since2, until=until2, cutoff=cutoff2)
    assert partial["comparison"]["status"] == "held"
    assert partial["comparison"]["metrics"]["verified_delivery"]["status"] == "held"
    assert partial["comparison"]["metrics"]["verified_delivery"]["delta"] is None
    assert "sparse-cohort" in partial["comparison"]["metrics"]["verified_delivery"]["held_reasons"]


def test_pr_uncertainty_clusters_split_work_outside_delivery_window(snapshot):
    before = _build(snapshot)
    before_fr = before["metrics"]["first_review_exact_head"]["interval"]
    before_mg = before["metrics"]["merge_within_followup"]["interval"]
    assert before_fr is not None and before_fr["clusters"] == 2
    assert before_mg is not None and before_mg["clusters"] == 2

    _edit(snapshot, ("UPDATE ticket_transitions SET at = ? WHERE ticket_id = '2' AND to_state = 'merged'", END + 100))
    after = _build(snapshot)
    assert [row["initiative"].rsplit(":", 1)[-1] for row in after["initiatives"]] == ["3", "4"]
    prs = {row["ticket"]: row for row in after["prs"]}
    assert prs["1"]["initiative"] == prs["2"]["initiative"]
    after_fr = after["metrics"]["first_review_exact_head"]["interval"]
    assert after_fr == before_fr
    after_mg = after["metrics"]["merge_within_followup"]["interval"]
    assert after_mg is not None and after_mg["clusters"] == 2


def test_prior_window_boundary_is_not_double_counted(tmp_path):
    db_path = tmp_path / "boundary.db"
    since, until, cutoff = _populate_cohort_window(
        db_path,
        prior_specs=[("low", 0, True)] * 9,
        current_specs=[("low", 0, True)] * 10,
    )
    _edit(
        db_path,
        ("UPDATE feeder_items SET issue_created_at = ?, seen_at = ? WHERE ticket_id = '10'", T0 - 35, T0 - 30),
        ("UPDATE ticket_transitions SET at = ? WHERE ticket_id = '10' AND to_state = 'building'", T0 - 30),
        ("UPDATE jobs SET created_at = ? WHERE ticket_id = '10'", T0 - 20),
        ("UPDATE ticket_transitions SET at = ? WHERE ticket_id = '10' AND to_state = 'merged'", T0),
    )
    ledger = scorecard.build(db_path, [REPO], since=since, until=until, cutoff=cutoff)
    comp = ledger["comparison"]
    assert (comp["prior_n"], comp["current_n"]) == (9, 10)
    assert comp["status"] == "held"
    assert "sparse-cohort" in comp["held_reasons"]
    assert comp["metrics"]["verified_delivery"]["status"] == "held"
    assert comp["metrics"]["verified_delivery"]["delta"] is None

    _edit(db_path, ("UPDATE ticket_transitions SET at = ? WHERE ticket_id = '10' AND to_state = 'merged'", T0 - 0.5))
    shifted = scorecard.build(db_path, [REPO], since=since, until=until, cutoff=cutoff)
    scomp = shifted["comparison"]
    assert (scomp["prior_n"], scomp["current_n"]) == (10, 9)
    assert scomp["status"] == "held"
    assert "sparse-cohort" in scomp["held_reasons"]

    _edit(db_path, ("UPDATE ticket_transitions SET to_state = 'abandoned', at = ? WHERE ticket_id = '10' AND to_state = 'merged'", T0))
    non_shipped = scorecard.build(db_path, [REPO], since=since, until=until, cutoff=cutoff)
    ncomp = non_shipped["comparison"]
    assert (ncomp["prior_n"], ncomp["current_n"]) == (9, 10)
    assert ncomp["status"] == "held"
    assert "sparse-cohort" in ncomp["held_reasons"]


def _cli(path, cutoff: float, seed: str) -> bytes:
    argv = [
        sys.executable, str(Path(scorecard.__file__)), "--db", str(path), "--project", REPO,
        "--since", SINCE, "--until", UNTIL, "--cutoff", eval_corpus._iso(cutoff),
    ]
    env = {**os.environ, "PYTHONHASHSEED": seed}
    return subprocess.run(argv, check=True, capture_output=True, env=env).stdout


def test_frozen_fixture_reproduces_and_later_activity_reaches_only_later_snapshots(measured, tmp_path):
    with closing(sqlite3.connect(measured)) as db, db:
        _verdict(db, "2", "c2-old", H2, "REVISE", T0 + 600, accepted=False, handled=T0 + 610)
        db.execute("UPDATE job_telemetry SET cost_usd = NULL WHERE started_at = ?", (T0 + 3110,))
        db.execute("CREATE TABLE shipped_outcomes (repo TEXT, ticket_id TEXT, revert INTEGER, recorded_at REAL)")
        db.execute("INSERT INTO shipped_outcomes VALUES (?, '2', 1, ?)", (REPO, T0 + 5000))
        db.executemany(
            "INSERT INTO decisions (repo, ticket_id, question_id, position, answerer, answered_at) VALUES (?, ?, 'q', ?, ?, ?)",
            [(REPO, "2", 1, "Alice", T0 + 50), (REPO, "2", 2, "claude-bot", T0 + 60)],
        )
        _job(db, "j3qa", "3", "qa", T0 + 3150)
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    week1 = frozen / "orch-week1.db"
    shutil.copy(measured, week1)
    week1.chmod(0o444)
    frozen.chmod(0o555)
    try:
        digest = hashlib.sha256(week1.read_bytes()).hexdigest()
        first, second = _cli(week1, MATURE, "1"), _cli(week1, MATURE, "2")
        assert sorted(p.name for p in frozen.iterdir()) == ["orch-week1.db"]
        assert hashlib.sha256(week1.read_bytes()).hexdigest() == digest
    finally:
        frozen.chmod(0o755)
    assert first == second
    ledger = json.loads(first)

    prs = {row["ticket"]: row for row in ledger["prs"]}
    initiatives = {row["initiative"].rsplit(":", 1)[-1]: row for row in ledger["initiatives"]}
    assert initiatives["101"]["attempt_tickets"] == ["1", "2"]
    assert (prs["2"]["first_head"], prs["2"]["latest_head"], prs["2"]["first_verdict"]["head"]) == (H2, H3, H2)
    assert ledger["metrics"]["cost_usd"]["missing"] == 1
    assert ledger["metrics"]["escaped_defects"]["numerator"] == 1
    assert initiatives["101"]["known_human_interventions"] == 1
    assert ledger["denominators"]["delivery"]["by_status"] == {"escaped": 1, "lost": 1, "pending": 1}
    assert ledger["metrics"]["cost_usd"]["expected"] == 8

    week2 = tmp_path / "orch-week2.db"
    shutil.copy(week1, week2)
    week2.chmod(0o644)
    later = MATURE + HOUR
    with closing(sqlite3.connect(week2)) as db, db:
        _job(db, "j4b", "4", "build", later)
        _verdict(db, "4", "c4", H5, "APPROVE", later, accepted=True, handled=later)
        _move(db, "4", "merged", later + 60)
        db.execute("INSERT INTO shipped_outcomes VALUES (?, '3', 1, ?)", (REPO, later))
        db.execute(
            "INSERT INTO decisions (repo, ticket_id, question_id, position, answerer, answered_at) "
            "VALUES (?, '4', 'q', 1, 'Alice', ?)",
            (REPO, later),
        )
    assert _cli(week1, MATURE, "3") == first
    replayed = json.loads(_cli(week2, MATURE, "4"))
    for report in (ledger, replayed):
        del report["manifest"]["source"]
        del report["manifest"]["ledger_sha256"]
    assert replayed == ledger
    assert (prs["4"]["merged_at"], prs["4"]["review_rounds"]) == (None, None)
    advanced = {row["ticket"]: row for row in json.loads(_cli(week2, later + 120, "5"))["prs"]}
    assert (advanced["4"]["merged_at"], advanced["4"]["review_rounds"]) == (later + 60, 1)
