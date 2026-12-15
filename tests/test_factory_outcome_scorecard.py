from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing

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
