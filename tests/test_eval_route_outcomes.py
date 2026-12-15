from __future__ import annotations

import json
import random
import sqlite3
from contextlib import closing

import pytest

from lib import eval_corpus, eval_route_outcomes, eval_route_trace, eval_route_units, exposure, post_ship
from lib.eval_route_outcomes import EvalRouteOutcomesError

REPO_A = "acme/alpha"
REPO_B = "acme/beta"
DAY = 86400.0
BASE_TS = 1_700_000_000.0
MATURE_CUTOFF = BASE_TS + 14 * DAY
TEMPLATE = "c" * 64


def _job(n: int) -> str:
    return f"{n:032x}"


def _routing(**routing: object) -> str:
    return json.dumps({"routing": routing})


def _expose(db: sqlite3.Connection, n: int, harness: str, model: str, effort: str, at: float) -> None:
    db.execute(
        "INSERT INTO job_exposure (job_id, model, cli_version, brief_sha256, skill_paths, host, factory_revision, "
        "recorded_at, effort, harness, skills_lock_sha, brief_template_hash) "
        "VALUES (?, ?, '1.0.0', ?, '[]', 'host-1', ?, ?, ?, ?, ?, ?)",
        (_job(n), model, "d" * 64, "e" * 40, at, effort, harness, "f" * 64, TEMPLATE),
    )


def _complete_row(
    work_key: str,
    *,
    project: str = REPO_A,
    risk: str = "low",
    task_class: str = "feature",
    assigned_route: str = "claude/opus",
    executed_route: str = "claude/opus",
    attempt_id: str | None = None,
    event_id: str | None = None,
    role: str = "build",
    attempt: int = 1,
    started_at: float = BASE_TS,
    finished_at: float = BASE_TS + 120.0,
    active_seconds: float = 40.0,
    tokens: int = 2000,
    cost_usd: float = 0.50,
    status: str = "complete",
    first_review_verdict: str | None = "approve",
    post_ship_source: str | None = "clean-shipped",
    **extra: object,
) -> dict[str, object]:
    row: dict[str, object] = {
        "event_id": event_id or f"ev-{project}-{work_key}-{role}-{attempt}",
        "project": project,
        "work_key": work_key,
        "risk": risk,
        "task_class": task_class,
        "attempt_id": attempt_id or f"att-{project}-{work_key}-{role}-{attempt}",
        "role": role,
        "attempt": attempt,
        "assigned_route": assigned_route,
        "executed_route": executed_route,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "active_seconds": active_seconds,
        "tokens": tokens,
        "cost_usd": cost_usd,
    }
    if first_review_verdict is not None:
        row["first_review_verdict"] = first_review_verdict
    if post_ship_source is not None:
        row["post_ship_source"] = post_ship_source
        row["shipped_at"] = finished_at
    row.update(extra)
    return row


def test_ac1_cohort_counts_denominators_pending_unadjudicated_and_segments():
    rows = [
        _complete_row("1", project=REPO_A, risk="low", task_class="feature", assigned_route="claude/opus",
                      executed_route="claude/opus", cost_usd=1.0, tokens=2000, active_seconds=40.0,
                      started_at=BASE_TS, finished_at=BASE_TS + 100.0, first_review_verdict="approve",
                      post_ship_source="clean-shipped"),
        _complete_row("2", project=REPO_A, risk="low", task_class="feature", assigned_route="claude/opus",
                      executed_route="claude/opus", cost_usd=1.5, tokens=3000, active_seconds=50.0,
                      started_at=BASE_TS + 200.0, finished_at=BASE_TS + 320.0, first_review_verdict="approve",
                      post_ship_source="revert"),
        _complete_row("3", project=REPO_A, risk="low", task_class="feature", assigned_route="claude/opus",
                      executed_route="claude/opus", cost_usd=2.0, tokens=4000, active_seconds=80.0,
                      started_at=BASE_TS + 400.0, finished_at=BASE_TS + 700.0, first_review_verdict="revise",
                      post_ship_source="clean-shipped"),
        _complete_row("4", project=REPO_A, risk="low", task_class="feature", assigned_route="claude/opus",
                      executed_route="claude/opus", status="running", cost_usd=0.4, tokens=800,
                      active_seconds=20.0, started_at=BASE_TS + 800.0, finished_at=BASE_TS + 830.0,
                      first_review_verdict=None, post_ship_source=None),
        _complete_row("5", project=REPO_A, risk="low", task_class="feature", assigned_route="claude/opus",
                      executed_route="claude/opus", cost_usd=0.6, tokens=1200, active_seconds=30.0,
                      started_at=MATURE_CUTOFF - 2 * DAY - 100.0, finished_at=MATURE_CUTOFF - 2 * DAY,
                      first_review_verdict="approve", post_ship_source="immature"),
        _complete_row("1", project=REPO_B, risk="high", task_class="bug-fix", assigned_route="codex/gpt-5",
                      executed_route="codex/gpt-5", status="failed", attempt=1, cost_usd=1.0, tokens=2000,
                      active_seconds=30.0, started_at=BASE_TS, finished_at=BASE_TS + 60.0,
                      first_review_verdict=None, post_ship_source=None),
        _complete_row("1", project=REPO_B, risk="high", task_class="bug-fix", assigned_route="codex/gpt-5",
                      executed_route="gemini/pro", fallback=True, status="complete", attempt=2, cost_usd=2.0,
                      tokens=4000, active_seconds=60.0, started_at=BASE_TS + 70.0, finished_at=BASE_TS + 190.0,
                      first_review_verdict="approve", post_ship_source="clean-shipped"),
    ]
    findings = [
        {"repo": REPO_A, "ticket": "3", "id": "f-1", "round": 1, "outcome": "open"},
        {"repo": REPO_A, "ticket": "3", "id": "f-1", "round": 2, "outcome": "fixed"},
        {"repo": REPO_A, "ticket": "1", "id": "f-2", "round": 1, "outcome": "overruled", "adjudication": "false-positive"},
        {"repo": REPO_A, "ticket": "2", "id": "f-3", "round": 1, "outcome": "overruled"},
        {"repo": REPO_B, "ticket": "1", "id": "f-1", "round": 1, "outcome": "overruled", "adjudication": "coverage"},
    ]
    events = [
        {"repo": REPO_A, "ticket": "2", "actor": "human", "kind": "decision", "subject": "revert-policy"},
        {"repo": REPO_A, "ticket": "2", "actor": "human", "kind": "decision", "subject": "revert-policy"},
        {"repo": REPO_A, "ticket": "3", "actor": "human", "kind": "decision", "subject": "api-shape"},
        {"repo": REPO_A, "ticket": "3", "actor": "bot", "kind": "answer", "subject": "clarify"},
        {"repo": REPO_A, "ticket": "3", "actor": "bot", "kind": "wake", "subject": "retry-1"},
        {"repo": REPO_A, "ticket": "3", "actor": "bot", "kind": "wake", "subject": "retry-1"},
    ]
    followups = [
        {"repo": REPO_A, "ticket": "2", "issue": "99", "status": "filed"},
    ]

    report = eval_route_outcomes.build(
        rows,
        findings=findings,
        events=events,
        followups=followups,
        cutoff=MATURE_CUTOFF,
    )

    overall = report.overall
    assert overall.effective_units == 6
    assert overall.counts.assigned == 6
    assert overall.counts.pending == 1
    assert overall.verified_deliveries == 3
    assert overall.immature_units == 1
    assert overall.unadjudicated_units == 1

    vd = overall.verified_deliveries_per_assigned_unit
    assert (vd.numerator, vd.denominator, vd.pending, vd.unadjudicated) == (3, 6, 1, 1)
    assert vd.value == 0.5
    assert vd.status == "estimated"
    vd_adj = overall.verified_deliveries_per_adjudicated_unit
    assert (vd_adj.numerator, vd_adj.denominator, vd_adj.pending, vd_adj.unadjudicated) == (3, 4, 1, 1)
    assert vd_adj.value == 0.75
    assert vd_adj.status == "estimated"

    assert overall.first_approval_with_followup.numerator == 1
    assert overall.first_approval_with_followup.denominator == 4
    assert overall.first_approval_with_followup.pending == 1
    assert overall.first_approval_with_followup.unadjudicated == 1
    assert overall.first_approval_without_followup.numerator == 2
    assert overall.first_approval_without_followup.denominator == 4
    assert overall.first_approval_without_followup.pending == 1
    assert overall.first_approval_without_followup.unadjudicated == 1

    esc = overall.mature_confirmed_escapes
    assert (esc.numerator, esc.denominator, esc.pending, esc.unadjudicated) == (1, 4, 1, 1)
    assert overall.reversions == 1
    assert overall.verified_regressions == 0

    fb = overall.false_blocks
    assert (fb.numerator, fb.denominator, fb.unadjudicated) == (1, 3, 1)
    assert fb.status == "estimated"
    assert overall.distinct_findings == 4
    assert overall.finding_repeats == 1

    hd = overall.human_decisions
    assert (hd.human_decisions, hd.units_with_human_decision, hd.bot_answers, hd.wakes, hd.repeated_wakes) == (
        2, 2, 1, 2, 1
    )
    assert (hd.denominator, hd.pending, hd.unadjudicated) == (5, 1, 0)

    assert set(report.by_assigned_route) == {"claude/opus", "codex/gpt-5"}
    assert set(report.by_executed_path) == {"claude/opus", "codex/gpt-5 -> gemini/pro"}
    assert report.by_assigned_route["codex/gpt-5"].effective_units == 1
    assert report.by_assigned_route["codex/gpt-5"].fallback_units == 1
    assert report.by_assigned_route["codex/gpt-5"].costs.total_cost_usd == 3.0
    assert report.by_assigned_route["codex/gpt-5"].costs.retries == 1
    assert report.by_executed_path["codex/gpt-5 -> gemini/pro"].costs.total_cost_usd == 3.0

    assert set(report.by_segment) == {
        f"{REPO_A}|low|feature",
        f"{REPO_B}|high|bug-fix",
    }
    seg_b = report.by_segment[f"{REPO_B}|high|bug-fix"]
    assert (seg_b.project, seg_b.risk, seg_b.task_class) == (REPO_B, "high", "bug-fix")
    assert set(seg_b.by_assigned_route) == {"codex/gpt-5"}
    assert set(seg_b.by_executed_path) == {"codex/gpt-5 -> gemini/pro"}
    assert report.reconciliation.reconciled is True


def test_ac2_fast_approval_followed_by_repair_wall_vs_active_percentiles_and_reconciliation():
    rows = [
        _complete_row("10", role="build", attempt=1, attempt_id="u1-b1",
                      assigned_route="fast-route", executed_route="fast-route",
                      started_at=BASE_TS, finished_at=BASE_TS + 80.0, active_seconds=30.0,
                      tokens=1000, cost_usd=0.25, first_review_verdict=None, post_ship_source=None),
        _complete_row("10", role="review", attempt=1, attempt_id="u1-r1",
                      assigned_route="fast-route", executed_route="fast-route",
                      started_at=BASE_TS + 80.0, finished_at=BASE_TS + 100.0, active_seconds=10.0,
                      tokens=500, cost_usd=0.05, first_review_verdict="approve",
                      post_ship_source="regression-fix", shipped_at=BASE_TS + 100.0),
        _complete_row("11", work_kind="repair", repair_of="10", role="build", attempt=1, attempt_id="u1-rep-b1",
                      risk="medium", task_class="bug-fix",
                      assigned_route="deep-route", executed_route="deep-route",
                      started_at=BASE_TS + 500.0, finished_at=BASE_TS + 800.0, active_seconds=160.0,
                      tokens=3500, cost_usd=1.20, first_review_verdict=None, post_ship_source=None),
        _complete_row("11", work_kind="repair", repair_of="10", role="review", attempt=1, attempt_id="u1-rep-r1",
                      risk="medium", task_class="bug-fix",
                      assigned_route="deep-route", executed_route="deep-route",
                      started_at=BASE_TS + 800.0, finished_at=BASE_TS + 900.0, active_seconds=20.0,
                      tokens=1000, cost_usd=0.30, first_review_verdict="approve",
                      post_ship_source="clean-shipped", shipped_at=BASE_TS + 900.0),
        _complete_row("20", role="build", attempt=1, attempt_id="u2-b1",
                      assigned_route="fast-route", executed_route="fast-route",
                      started_at=BASE_TS, finished_at=BASE_TS + 300.0, active_seconds=100.0,
                      tokens=2000, cost_usd=0.70, first_review_verdict="approve",
                      post_ship_source="clean-shipped", shipped_at=BASE_TS + 300.0),
        _complete_row("30", role="build", attempt=1, attempt_id="u3-b1",
                      assigned_route="fast-route", executed_route="fast-route",
                      status="failed", started_at=BASE_TS, finished_at=BASE_TS + 200.0, active_seconds=90.0,
                      tokens=4000, cost_usd=2.50, first_review_verdict=None, post_ship_source=None),
    ]

    followups = [{"repo": REPO_A, "ticket": "10", "status": "filed", "created_at": BASE_TS + 200.0}]
    report = eval_route_outcomes.build(rows, followups=followups, cutoff=MATURE_CUTOFF)
    assert report.reconciliation.reconciled is True
    assert report.reconciliation.discrepancies == ()

    by_key = {u.work_keys[0]: u for u in report.units}
    u1 = by_key["10"]
    assert u1.assigned_route == "fast-route"
    assert u1.executed_path == "fast-route -> deep-route"
    assert (u1.risk, u1.task_class) == ("low", "feature")
    assert u1.distinct_attempts == 4
    assert u1.repair_attempts == 2
    assert u1.repairs == 1
    assert u1.active_seconds == 220.0
    assert u1.repair_active_seconds == 180.0
    assert u1.wall_seconds == 900.0
    assert u1.repair_wall_seconds == 400.0
    assert u1.tokens == 6000
    assert u1.cost_usd == 1.80
    assert u1.verified_delivery is True
    assert u1.mature_confirmed_escape is True
    assert u1.first_approval_bucket == "with-followup"

    fast = report.by_assigned_route["fast-route"]
    assert fast.effective_units == 3
    assert fast.verified_deliveries == 2
    assert fast.counts.lost == 1
    assert fast.first_approval_with_followup.numerator == 1
    assert fast.first_approval_without_followup.numerator == 1
    assert fast.mature_confirmed_escapes.numerator == 1
    assert fast.mature_confirmed_escapes.denominator == 2

    assert fast.wall_time.p50_seconds == 600.0
    assert fast.wall_time.p90_seconds == 840.0
    assert fast.active_time.p50_seconds == 160.0
    assert fast.active_time.p90_seconds == 208.0
    assert fast.active_time.total_seconds == 410.0

    assert fast.costs.total_cost_usd == 5.0
    assert fast.costs.cost_per_verified_delivery_usd == 2.5
    assert fast.costs.cost_per_verified_delivery_status == "measured"
    assert fast.costs.total_tokens == 12000
    assert fast.costs.tokens_per_verified_delivery == 6000.0
    assert fast.costs.tokens_per_verified_delivery_status == "measured"

    assert report.reconciliation.source_rows == 6
    assert report.reconciliation.source_distinct_attempts == 6
    assert report.reconciliation.known_cost_usd == pytest.approx(5.0)
    assert report.reconciliation.known_tokens == 12000
    assert report.reconciliation.known_active_seconds == pytest.approx(410.0)

    rng = random.Random(42)
    shuffled = [*rows, rows[0], rows[2]]
    rng.shuffle(shuffled)
    replayed = eval_route_outcomes.build(shuffled, followups=followups, cutoff=MATURE_CUTOFF)
    assert replayed.reconciliation.duplicate_events_ignored == 2
    assert replayed.overall == report.overall
    assert replayed.by_assigned_route == report.by_assigned_route
    assert replayed.by_executed_path == report.by_executed_path
    assert replayed.by_segment == report.by_segment


def test_ac2_explicit_wall_seconds_includes_repair_and_rejects_partial_repair_timing():
    rows = [
        _complete_row("1", attempt_id="a1", started_at=None, finished_at=None,
                      wall_seconds=120.0, active_seconds=40.0, shipped_at=BASE_TS,
                      post_ship_source="regression-fix"),
        _complete_row("2", work_kind="repair", repair_of="1", attempt_id="a2",
                      started_at=None, finished_at=None, wall_seconds=300.0, active_seconds=80.0,
                      shipped_at=BASE_TS + 500.0, post_ship_source="clean-shipped"),
    ]
    report = eval_route_outcomes.build(rows, cutoff=MATURE_CUTOFF)
    u = report.units[0]
    assert u.wall_seconds == 420.0
    assert u.repair_wall_seconds == 300.0
    assert u.active_seconds == 120.0

    rows_partial = [
        rows[0],
        {**rows[1], "wall_seconds": None},
    ]
    partial = eval_route_outcomes.build(rows_partial, cutoff=MATURE_CUTOFF)
    assert partial.units[0].wall_seconds is None
    assert partial.overall.wall_time.p50_seconds is None
    assert partial.overall.wall_time.missing_telemetry == 1
    assert partial.overall.wall_time.status == "unavailable"


def test_ac3_unknown_price_partial_telemetry_zero_deliveries_and_immature_cannot_yield_free_success():
    unknown_price = eval_route_outcomes.build(
        [
            _complete_row("1", harness="unpriced-harness", cost_usd=None, tokens=None,
                          tokens_in=5000, tokens_out=1000),
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert unknown_price.overall.verified_deliveries == 1
    assert unknown_price.overall.costs.unknown_price_attempts == 1
    assert unknown_price.overall.costs.cost_complete is False
    assert unknown_price.overall.costs.total_cost_usd is None
    assert unknown_price.overall.costs.cost_per_verified_delivery_usd is None
    assert unknown_price.overall.costs.cost_per_verified_delivery_status == "unavailable"
    assert unknown_price.overall.costs.tokens_per_verified_delivery == 6000.0

    partial = eval_route_outcomes.build(
        [
            _complete_row("1", cost_usd=1.0, tokens=2000, active_seconds=30.0),
            _complete_row("2", cost_usd=None, tokens=None, active_seconds=None, tokens_unknown=1),
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert partial.overall.costs.cost_complete is False
    assert partial.overall.costs.tokens_complete is False
    assert partial.overall.costs.active_complete is False
    assert partial.overall.costs.cost_per_verified_delivery_usd is None
    assert partial.overall.costs.tokens_per_verified_delivery is None
    assert partial.overall.active_time.missing_telemetry == 1
    assert partial.overall.active_time.status == "estimated"

    zero_verified = eval_route_outcomes.build(
        [
            _complete_row("1", status="failed", cost_usd=2.0, tokens=4000,
                          first_review_verdict=None, post_ship_source=None),
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert zero_verified.overall.verified_deliveries == 0
    assert zero_verified.overall.verified_deliveries_per_assigned_unit.value == 0.0
    assert zero_verified.overall.costs.cost_per_verified_delivery_usd is None
    assert zero_verified.overall.costs.tokens_per_verified_delivery is None
    assert zero_verified.overall.wall_time.p50_seconds is None
    assert zero_verified.overall.active_time.p50_seconds is None

    immature_claimed_clean = eval_route_outcomes.build(
        [
            _complete_row("1", finished_at=MATURE_CUTOFF - 2 * DAY, shipped_at=MATURE_CUTOFF - 2 * DAY,
                          post_ship_source="clean-shipped", first_review_verdict="approve"),
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert immature_claimed_clean.overall.verified_deliveries == 0
    assert immature_claimed_clean.overall.immature_units == 1
    assert immature_claimed_clean.overall.unadjudicated_units == 1
    assert immature_claimed_clean.overall.verified_deliveries_per_assigned_unit.value == 0.0
    assert immature_claimed_clean.overall.verified_deliveries_per_assigned_unit.status == "estimated"
    assert immature_claimed_clean.overall.verified_deliveries_per_adjudicated_unit.value is None
    assert immature_claimed_clean.overall.verified_deliveries_per_adjudicated_unit.status == "unavailable"
    assert immature_claimed_clean.overall.first_approval_without_followup.numerator == 0
    assert immature_claimed_clean.overall.first_approval_without_followup.unadjudicated == 1
    assert immature_claimed_clean.overall.costs.cost_per_verified_delivery_usd is None

    missing_exec = eval_route_outcomes.build(
        [
            _complete_row("1", cost_usd=1.0, tokens=2000, active_seconds=30.0),
        ],
        trace_attempts=[
            {
                "project": REPO_A,
                "ticket_id": "1",
                "role": "review",
                "attempt": 1,
                "retry": False,
                "requested": {"harness": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "executed": {"harness": "unknown", "model": "unknown", "effort": "unknown"},
                "route": "missing-execution",
            }
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert missing_exec.overall.costs.missing_execution_attempts == 1
    assert missing_exec.overall.costs.cost_complete is False
    assert missing_exec.overall.costs.cost_per_verified_delivery_usd is None
    assert missing_exec.overall.costs.tokens_per_verified_delivery is None


def test_ac3_builtin_complete_and_missing_data_controls():
    suite = eval_route_outcomes.controls()
    assert set(suite) == {"complete", "missing_data"}

    complete = suite["complete"]
    assert complete.reconciliation.reconciled is True
    assert complete.overall.verified_deliveries > 0
    assert complete.overall.verified_deliveries_per_assigned_unit.status == "measured"
    assert complete.overall.first_approval_with_followup.status == "measured"
    assert complete.overall.first_approval_without_followup.status == "measured"
    assert complete.overall.mature_confirmed_escapes.status == "measured"
    assert complete.overall.false_blocks.status == "measured"
    assert complete.overall.human_decisions.status == "measured"
    assert complete.overall.wall_time.status == "measured"
    assert complete.overall.active_time.status == "measured"
    assert complete.overall.costs.cost_complete is True
    assert complete.overall.costs.tokens_complete is True
    assert complete.overall.costs.cost_per_verified_delivery_usd is not None
    assert complete.overall.costs.cost_per_verified_delivery_status == "measured"
    assert complete.overall.costs.tokens_per_verified_delivery is not None

    missing = suite["missing_data"]
    assert missing.reconciliation.reconciled is True
    assert missing.overall.verified_deliveries == 0
    assert missing.overall.immature_units >= 1
    assert missing.overall.costs.unknown_price_attempts >= 1
    assert missing.overall.costs.cost_complete is False
    assert missing.overall.costs.tokens_complete is False
    assert missing.overall.costs.cost_per_verified_delivery_usd is None
    assert missing.overall.costs.cost_per_verified_delivery_status == "unavailable"
    assert missing.overall.costs.tokens_per_verified_delivery is None
    assert missing.overall.costs.tokens_per_verified_delivery_status == "unavailable"
    assert missing.overall.wall_time.p50_seconds is None
    assert missing.overall.active_time.p50_seconds is None
    assert missing.overall.first_approval_without_followup.numerator == 0


def test_pricing_fallback_marks_estimated_and_respects_custom_table():
    rows = [
        _complete_row(
            "1",
            harness="claude",
            cost_usd=None,
            tokens=None,
            tokens_in=1_000_000,
            tokens_cached=0,
            tokens_out=100_000,
        ),
    ]
    report = eval_route_outcomes.build(rows, cutoff=MATURE_CUTOFF)
    assert report.overall.costs.cost_complete is True
    assert report.overall.costs.cost_estimated_attempts == 1
    assert report.overall.costs.total_cost_usd == pytest.approx(4.5)
    assert report.overall.costs.cost_per_verified_delivery_usd == pytest.approx(4.5)
    assert report.overall.costs.cost_per_verified_delivery_status == "estimated"

    unpriced = eval_route_outcomes.build(rows, cutoff=MATURE_CUTOFF, pricing={})
    assert unpriced.overall.costs.unknown_price_attempts == 1
    assert unpriced.overall.costs.cost_complete is False
    assert unpriced.overall.costs.cost_per_verified_delivery_usd is None


def test_from_snapshot_joins_trace_post_ship_telemetry_verdicts_followups_and_exports_stably(tmp_path):
    db_path = tmp_path / "orch.db"
    ship_1 = BASE_TS + 100.0
    ship_2 = BASE_TS + 400.0
    cutoff = BASE_TS + 10 * DAY
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(
            """
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL);
            CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT, merged_head TEXT);
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT, ticket_id TEXT, action TEXT, state TEXT,
                               created_at REAL, recipient TEXT, attempt INTEGER, detail TEXT);
            CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, bot TEXT, harness TEXT, repo TEXT,
                                        started_at REAL, finished_at REAL, elapsed_seconds REAL,
                                        tokens_in INTEGER, tokens_cached INTEGER, tokens_out INTEGER,
                                        tokens_unknown INTEGER, cost_usd REAL, cost_estimated INTEGER);
            CREATE TABLE feeder_items (repo TEXT, issue TEXT, ticket_id TEXT, title TEXT, bug INTEGER,
                                       risk TEXT, state TEXT, issue_created_at REAL, seen_at REAL,
                                       pr_number TEXT, touches TEXT);
            CREATE TABLE verdict_heads (repo TEXT, ticket_id TEXT, comment_id TEXT, head TEXT,
                                        verdict TEXT, review_round INTEGER, posted_at REAL);
            CREATE TABLE review_events (repo TEXT, ticket_id TEXT, comment_id TEXT, outcome TEXT);
            CREATE TABLE ship_intents (repo TEXT, ticket_id TEXT, comment_id TEXT);
            CREATE TABLE followup_filings (repo TEXT, ticket_id TEXT, issue_number INTEGER, status TEXT, created_at REAL);
            CREATE TABLE engine_decisions (repo TEXT, ticket_id TEXT, outcome TEXT, decided_at REAL);
            CREATE TABLE decisions (repo TEXT, ticket_id TEXT, answer_id TEXT, position INTEGER,
                                    question_id TEXT, question TEXT, options TEXT, choice TEXT,
                                    answerer TEXT, answered_at REAL, url TEXT);
            """
        )
        db.execute(exposure.DDL)
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '1', 'building', ?)", (REPO_A, BASE_TS))
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '1', 'merged', ?)", (REPO_A, ship_1))
        db.execute("INSERT INTO ticket_state VALUES (?, '1', 'merged', ?)", (REPO_A, "a" * 40))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '101', '1', 'feat: alpha', 0, 'low', 'done', ?, ?, '1', '[\"lib/a.py\"]')",
            (REPO_A, BASE_TS - 10.0, BASE_TS),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '1', 'build', 'done', ?, 'codex', 1, ?)",
            (_job(1), REPO_A, BASE_TS + 5.0, _routing(builder="codex", reviewer="claude", builder_model="gpt-5.5")),
        )
        _expose(db, 1, "codex", "gpt-5.5", "medium", BASE_TS + 10.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 45.0, 2000, 0, 500, 0, 0.75, 0)",
            (_job(1), REPO_A, BASE_TS + 10.0, BASE_TS + 55.0),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '1', 'review', 'done', ?, 'claude', 1, ?)",
            (_job(2), REPO_A, BASE_TS + 60.0, _routing(builder="codex", reviewer="claude", reviewer_model="claude-opus-5-5")),
        )
        _expose(db, 2, "gemini", "gemini-3.8-pro", "high", BASE_TS + 65.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'gemini-bot', 'gemini', ?, ?, ?, 25.0, 1000, 0, 300, 0, 0.25, 0)",
            (_job(2), REPO_A, BASE_TS + 65.0, BASE_TS + 90.0),
        )
        db.execute(
            "INSERT INTO verdict_heads VALUES (?, '1', 'c-1', ?, 'APPROVE', 1, ?)",
            (REPO_A, "a" * 40, BASE_TS + 92.0),
        )
        db.execute("INSERT INTO ship_intents VALUES (?, '1', 'c-1')", (REPO_A,))

        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '2', 'building', ?)", (REPO_A, BASE_TS + 200.0))
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '2', 'merged', ?)", (REPO_A, ship_2))
        db.execute("INSERT INTO ticket_state VALUES (?, '2', 'merged', ?)", (REPO_A, "b" * 40))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '102', '2', 'fix: beta', 1, 'high', 'done', ?, ?, '2', '[\"lib/b.py\"]')",
            (REPO_A, BASE_TS + 190.0, BASE_TS + 200.0),
        )
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '103', NULL, 'Revert #102', 1, 'high', 'open', ?, ?, NULL, '[\"lib/b.py\"]')",
            (REPO_A, ship_2 + DAY, cutoff - 60.0),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '2', 'build', 'done', ?, 'codex', 1, ?)",
            (_job(3), REPO_A, BASE_TS + 210.0, _routing(builder="codex", reviewer="claude", builder_model="gpt-5.5")),
        )
        _expose(db, 3, "codex", "gpt-5.5", "medium", BASE_TS + 220.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 60.0, 3000, 0, 1000, 0, 1.50, 0)",
            (_job(3), REPO_A, BASE_TS + 220.0, BASE_TS + 280.0),
        )
        db.execute(
            "INSERT INTO verdict_heads VALUES (?, '2', 'c-2', ?, 'APPROVE', 1, ?)",
            (REPO_A, "b" * 40, BASE_TS + 350.0),
        )
        db.execute("INSERT INTO ship_intents VALUES (?, '2', 'c-2')", (REPO_A,))
        db.execute("INSERT INTO followup_filings VALUES (?, '2', 103, 'filed', ?)", (REPO_A, ship_2 + DAY))
        db.execute("INSERT INTO engine_decisions VALUES (?, '2', 'escalated', ?)", (REPO_A, BASE_TS + 360.0))
        db.execute(
            "INSERT INTO decisions VALUES (?, '2', 'ans-1', 1, 'q-1', 'Proceed?', '[\"yes\"]', 'yes', 'Alice', ?, NULL)",
            (REPO_A, BASE_TS + 365.0),
        )

        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '9', 'merged', ?)", (REPO_B, ship_1))
        db.execute("INSERT INTO feeder_items VALUES (?, '900', '9', 'other', 0, 'low', 'done', ?, ?, '9', '[]')",
                   (REPO_B, BASE_TS - 10.0, cutoff))

    cutoff_iso = eval_corpus._iso(cutoff)
    assert eval_route_trace.trace(db_path, REPO_A, cutoff=cutoff_iso)["cutoff"] == cutoff_iso

    out1 = tmp_path / "out1.json"
    out2 = tmp_path / "out2.json"
    report = eval_route_outcomes.export_snapshot(db_path, out1, projects=[REPO_A], cutoff=cutoff_iso)
    eval_route_outcomes.export_snapshot(db_path, out2, projects=[REPO_A], cutoff=cutoff_iso)

    assert out1.read_text(encoding="utf-8") == out2.read_text(encoding="utf-8")
    assert report.reconciliation.reconciled is True
    assert report.overall.effective_units == 2
    assert report.overall.verified_deliveries == 1
    assert report.overall.mature_confirmed_escapes.numerator == 1
    assert report.overall.mature_confirmed_escapes.denominator == 2
    assert report.overall.first_approval_without_followup.numerator == 1
    assert report.overall.first_approval_with_followup.numerator == 1
    assert report.overall.human_decisions.human_decisions == 1
    assert report.overall.human_decisions.wakes == 1
    assert report.overall.costs.total_cost_usd == pytest.approx(2.50)
    assert report.overall.costs.cost_per_verified_delivery_usd == pytest.approx(2.50)
    assert all(unit.project == REPO_A for unit in report.units)

    rendered = eval_route_outcomes.render(report)
    assert "assigned:" in rendered
    assert "actual:" in rendered
    assert "reconciled=true" in rendered

    with pytest.raises(EvalRouteOutcomesError):
        eval_route_outcomes.export_snapshot(db_path, db_path, projects=[REPO_A], cutoff=cutoff_iso)


def test_validation_rejects_invalid_inputs():
    with pytest.raises(EvalRouteOutcomesError):
        eval_route_outcomes.build([], maturity_seconds=0)
    with pytest.raises(EvalRouteOutcomesError):
        eval_route_outcomes.build([_complete_row("1", started_at=200.0, finished_at=100.0)], cutoff=MATURE_CUTOFF)
    with pytest.raises(EvalRouteOutcomesError):
        eval_route_outcomes.build([_complete_row("1", wall_seconds=-5.0)], cutoff=MATURE_CUTOFF)


def test_empty_cohort_and_unresolved_rows_reconcile_without_free_successes():
    empty = eval_route_outcomes.build([])
    assert empty.overall.effective_units == 0
    assert empty.overall.costs.cost_per_verified_delivery_usd is None
    assert empty.overall.wall_time.p50_seconds is None
    assert empty.reconciliation.reconciled is True

    with_unresolved = eval_route_outcomes.build(
        [
            _complete_row("1"),
            {"event_id": "bad-proj", "project": "not-a-slug", "work_key": "2", "status": "complete", "cost_usd": 1.0},
            {
                "event_id": "bad-parent",
                "project": REPO_A,
                "work_key": "3",
                "work_kind": "repair",
                "parent_unresolved": True,
                "status": "complete",
                "cost_usd": 1.0,
            },
        ],
        findings=[{"repo": REPO_A, "ticket": "999", "id": "f-unmatched", "outcome": "fixed"}],
        events=[{"repo": REPO_A, "ticket": "999", "actor": "human", "kind": "decision", "subject": "orphan"}],
        cutoff=MATURE_CUTOFF,
        events_observed=False,
    )
    assert with_unresolved.overall.effective_units == 1
    assert len(with_unresolved.unresolved) == 2
    assert with_unresolved.reconciliation.resolved_rows == 1
    assert with_unresolved.reconciliation.unresolved_rows == 2
    assert with_unresolved.reconciliation.findings_unmatched == 1
    assert with_unresolved.reconciliation.events_unmatched == 1
    assert with_unresolved.reconciliation.reconciled is True
    assert with_unresolved.overall.human_decisions.denominator == 0
    assert with_unresolved.overall.human_decisions.unadjudicated == 1
    assert with_unresolved.overall.human_decisions.status == "unavailable"


def test_post_ship_outcome_objects_and_immature_repair_cannot_yield_free_success():
    rows = [
        _complete_row("1", post_ship_source=None, shipped_at=BASE_TS),
        _complete_row("2", post_ship_source=None, shipped_at=BASE_TS),
        _complete_row("3", post_ship_source=None, shipped_at=BASE_TS),
    ]
    ps_outcomes = [
        post_ship.Outcome((REPO_A, "1"), BASE_TS + 7 * DAY, False, False, False),
        post_ship.Outcome((REPO_A, "2"), BASE_TS + 1 * DAY, True, True, False),
        post_ship.Outcome((REPO_A, "3"), MATURE_CUTOFF + DAY, True, False, True),
    ]
    report = eval_route_outcomes.build(rows, post_ship_records=ps_outcomes, cutoff=MATURE_CUTOFF)
    by_wk = {u.work_keys[0]: u for u in report.units}
    assert by_wk["1"].verified_delivery is True
    assert by_wk["2"].verified_delivery is False
    assert by_wk["2"].mature_confirmed_escape is True
    assert by_wk["3"].verified_delivery is False
    assert by_wk["3"].delivery_status == "immature"
    assert report.reconciliation.reconciled is True

    immature_repair = eval_route_outcomes.build(
        [
            _complete_row("10", post_ship_source="regression-fix", shipped_at=BASE_TS),
            _complete_row(
                "11",
                work_kind="repair",
                repair_of="10",
                post_ship_source="clean-shipped",
                started_at=MATURE_CUTOFF - DAY - 60.0,
                finished_at=MATURE_CUTOFF - DAY,
                shipped_at=MATURE_CUTOFF - DAY,
            ),
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert immature_repair.overall.verified_deliveries == 0
    assert immature_repair.overall.immature_units == 1
    assert immature_repair.overall.costs.cost_per_verified_delivery_usd is None

    encoded = json.dumps(report.to_dict(), sort_keys=True, allow_nan=False)
    assert json.loads(encoded)["reconciliation"]["reconciled"] is True


def test_from_snapshot_includes_non_shipped_lost_spend_and_pending_units(tmp_path):
    db_path = tmp_path / "orch_mixed.db"
    ship_1 = BASE_TS + 100.0
    cutoff = BASE_TS + 10 * DAY
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(
            """
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL);
            CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT, merged_head TEXT);
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT, ticket_id TEXT, action TEXT, state TEXT,
                               created_at REAL, recipient TEXT, attempt INTEGER, detail TEXT);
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
            """
        )
        db.execute(exposure.DDL)
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '1', 'building', ?)", (REPO_A, BASE_TS))
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '1', 'merged', ?)", (REPO_A, ship_1))
        db.execute("INSERT INTO ticket_state VALUES (?, '1', 'merged', ?)", (REPO_A, "a" * 40))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '101', '1', 'feat: ok', 0, 'low', 'done', ?, ?, '1', '[\"lib/a.py\"]')",
            (REPO_A, BASE_TS - 10.0, cutoff - 60.0),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '1', 'build', 'done', ?, 'codex', 1, ?)",
            (_job(1), REPO_A, BASE_TS + 5.0, _routing(builder="codex", reviewer="claude")),
        )
        _expose(db, 1, "codex", "gpt-5.5", "medium", BASE_TS + 10.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 40.0, 2000, 0, 500, 0, 1.00, 0)",
            (_job(1), REPO_A, BASE_TS + 10.0, BASE_TS + 50.0),
        )
        db.execute("INSERT INTO verdict_heads VALUES (?, '1', 'c-1', ?, 'APPROVE', 1, ?)", (REPO_A, "a" * 40, BASE_TS + 80.0))
        db.execute("INSERT INTO ship_intents VALUES (?, '1', 'c-1')", (REPO_A,))

        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '2', 'building', ?)", (REPO_A, BASE_TS + 200.0))
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '2', 'abandoned', ?)", (REPO_A, BASE_TS + 300.0))
        db.execute("INSERT INTO ticket_state VALUES (?, '2', 'abandoned', NULL)", (REPO_A,))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '102', '2', 'feat: lost', 0, 'low', 'abandoned', ?, ?, '2', '[]')",
            (REPO_A, BASE_TS + 190.0, cutoff - 60.0),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '2', 'build', 'failed', ?, 'codex', 1, ?)",
            (_job(2), REPO_A, BASE_TS + 210.0, _routing(builder="codex", reviewer="claude")),
        )
        _expose(db, 2, "codex", "gpt-5.5", "medium", BASE_TS + 215.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 60.0, 4000, 0, 1000, 0, 2.00, 0)",
            (_job(2), REPO_A, BASE_TS + 215.0, BASE_TS + 275.0),
        )

        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '3', 'building', ?)", (REPO_A, BASE_TS + 400.0))
        db.execute("INSERT INTO ticket_state VALUES (?, '3', 'building', NULL)", (REPO_A,))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '103', '3', 'feat: wip', 0, 'low', 'open', ?, ?, '3', '[]')",
            (REPO_A, BASE_TS + 390.0, cutoff - 60.0),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '3', 'build', 'running', ?, 'codex', 1, ?)",
            (_job(3), REPO_A, BASE_TS + 410.0, _routing(builder="codex", reviewer="claude")),
        )
        _expose(db, 3, "codex", "gpt-5.5", "medium", BASE_TS + 415.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 20.0, 1000, 0, 200, 0, 0.50, 0)",
            (_job(3), REPO_A, BASE_TS + 415.0, BASE_TS + 435.0),
        )

    cutoff_iso = eval_corpus._iso(cutoff)
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert report.reconciliation.reconciled is True
    assert report.overall.effective_units == 3
    assert report.overall.verified_deliveries == 1
    assert report.overall.counts.lost == 1
    assert report.overall.counts.pending == 1
    assert report.overall.costs.total_cost_usd == pytest.approx(3.50)
    assert report.overall.costs.cost_per_verified_delivery_usd == pytest.approx(3.50)
    assert report.overall.costs.cost_per_verified_delivery_status == "estimated"
    vd = report.overall.verified_deliveries_per_assigned_unit
    assert (vd.numerator, vd.denominator, vd.pending, vd.unadjudicated) == (1, 3, 1, 0)
    assert vd.value == pytest.approx(1 / 3, abs=1e-4)
    vd_adj = report.overall.verified_deliveries_per_adjudicated_unit
    assert (vd_adj.numerator, vd_adj.denominator, vd_adj.pending, vd_adj.unadjudicated) == (1, 2, 1, 0)
    assert vd_adj.value == 0.5
    assert report.overall.fallback_units == 0


def _make_snapshot_fixture(db_path, *, include_non_shipped: bool = True) -> tuple[float, str]:
    ship_1 = BASE_TS + 100.0
    cutoff = BASE_TS + 10 * DAY
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(
            """
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL);
            CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT, merged_head TEXT);
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo TEXT, ticket_id TEXT, action TEXT, state TEXT,
                               created_at REAL, recipient TEXT, attempt INTEGER, detail TEXT);
            CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, bot TEXT, harness TEXT, repo TEXT,
                                        started_at REAL, finished_at REAL, elapsed_seconds REAL,
                                        tokens_in INTEGER, tokens_cached INTEGER, tokens_out INTEGER,
                                        tokens_unknown INTEGER, cost_usd REAL, cost_estimated INTEGER,
                                        parent_job_id TEXT);
            CREATE TABLE feeder_items (repo TEXT, issue TEXT, ticket_id TEXT, title TEXT, bug INTEGER,
                                       risk TEXT, state TEXT, issue_created_at REAL, seen_at REAL,
                                       pr_number TEXT, touches TEXT);
            CREATE TABLE verdict_heads (repo TEXT, ticket_id TEXT, comment_id TEXT, head TEXT,
                                        verdict TEXT, review_round INTEGER, posted_at REAL);
            CREATE TABLE ship_intents (repo TEXT, ticket_id TEXT, comment_id TEXT);
            CREATE TABLE followup_filings (repo TEXT, ticket_id TEXT, issue_number INTEGER, status TEXT, created_at REAL);
            CREATE TABLE engine_decisions (repo TEXT, ticket_id TEXT, outcome TEXT, decided_at REAL);
            CREATE TABLE decisions (repo TEXT, ticket_id TEXT, answer_id TEXT, position INTEGER,
                                    question_id TEXT, question TEXT, options TEXT, choice TEXT,
                                    answerer TEXT, answered_at REAL, url TEXT);
            CREATE TABLE review_events (repo TEXT, ticket_id TEXT, comment_id TEXT, outcome TEXT);
            """
        )
        db.execute(exposure.DDL)
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '1', 'building', ?)", (REPO_A, BASE_TS))
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '1', 'merged', ?)", (REPO_A, ship_1))
        db.execute("INSERT INTO ticket_state VALUES (?, '1', 'merged', ?)", (REPO_A, "a" * 40))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '101', '1', 'feat: ok', 0, 'low', 'done', ?, ?, '1', '[\"lib/a.py\"]')",
            (REPO_A, BASE_TS - 10.0, cutoff - 60.0),
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '1', 'build', 'done', ?, 'codex', 1, ?)",
            (_job(1), REPO_A, BASE_TS + 5.0, _routing(builder="codex", reviewer="claude")),
        )
        _expose(db, 1, "codex", "gpt-5.5", "medium", BASE_TS + 10.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 40.0, 2000, 0, 500, 0, 1.00, 0, NULL)",
            (_job(1), REPO_A, BASE_TS + 10.0, BASE_TS + 50.0),
        )
        db.execute("INSERT INTO verdict_heads VALUES (?, '1', 'c-1', ?, 'APPROVE', 1, ?)", (REPO_A, "a" * 40, BASE_TS + 80.0))
        db.execute("INSERT INTO ship_intents VALUES (?, '1', 'c-1')", (REPO_A,))

        if include_non_shipped:
            db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '2', 'building', ?)", (REPO_A, BASE_TS + 200.0))
            db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '2', 'abandoned', ?)", (REPO_A, BASE_TS + 300.0))
            db.execute("INSERT INTO ticket_state VALUES (?, '2', 'abandoned', NULL)", (REPO_A,))
            db.execute(
                "INSERT INTO feeder_items VALUES (?, '102', '2', 'feat: lost', 0, 'low', 'abandoned', ?, ?, '2', '[]')",
                (REPO_A, BASE_TS + 190.0, cutoff - 60.0),
            )
            db.execute(
                "INSERT INTO jobs VALUES (?, ?, '2', 'build', 'failed', ?, 'codex', 1, ?)",
                (_job(2), REPO_A, BASE_TS + 210.0, _routing(builder="codex", reviewer="claude")),
            )
            _expose(db, 2, "codex", "gpt-5.5", "medium", BASE_TS + 215.0)
            db.execute(
                "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 60.0, 4000, 0, 1000, 0, 2.00, 0, NULL)",
                (_job(2), REPO_A, BASE_TS + 215.0, BASE_TS + 275.0),
            )
            db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '3', 'building', ?)", (REPO_A, BASE_TS + 400.0))
            db.execute("INSERT INTO ticket_state VALUES (?, '3', 'building', NULL)", (REPO_A,))
            db.execute(
                "INSERT INTO feeder_items VALUES (?, '103', '3', 'feat: wip', 0, 'low', 'open', ?, ?, '3', '[]')",
                (REPO_A, BASE_TS + 390.0, cutoff - 60.0),
            )
            db.execute(
                "INSERT INTO jobs VALUES (?, ?, '3', 'build', 'running', ?, 'codex', 1, ?)",
                (_job(3), REPO_A, BASE_TS + 410.0, _routing(builder="codex", reviewer="claude")),
            )
            _expose(db, 3, "codex", "gpt-5.5", "medium", BASE_TS + 415.0)
            db.execute(
                "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 20.0, 1000, 0, 200, 0, 0.50, 0, NULL)",
                (_job(3), REPO_A, BASE_TS + 415.0, BASE_TS + 435.0),
            )
    return cutoff, eval_corpus._iso(cutoff)


def test_f1_snapshot_freezes_assignments_and_spend_at_cutoff(tmp_path):
    db_path = tmp_path / "f1.db"
    cutoff, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=True)
    before = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)

    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '3', 'merged', 1701000000)",
            (REPO_A,),
        )
        db.execute("UPDATE ticket_state SET workflow_state = 'merged' WHERE repo = ? AND ticket_id = '3'", (REPO_A,))
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '3', 'review', 'done', 1700950000, 'claude', 1, ?)",
            (_job(30), REPO_A, _routing(builder="codex", reviewer="claude")),
        )
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'claude-bot', 'claude', ?, 1700950010, 1700950050, 40.0, 1000, 0, 500, 0, 1.25, 0, NULL)",
            (_job(30), REPO_A),
        )

    after = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert after.reconciliation.reconciled is True
    assert after.overall.counts.assigned == before.overall.counts.assigned == 3
    assert after.overall.counts.pending == before.overall.counts.pending == 1
    assert after.overall.costs.total_cost_usd == pytest.approx(3.50)
    assert after.overall == before.overall


def test_f2_verified_deliveries_per_assigned_unit_keeps_adjudicated_rate_and_pending_separate(tmp_path):
    db_path = tmp_path / "f2.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=True)
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    vd = report.overall.verified_deliveries_per_assigned_unit
    vd_adj = report.overall.verified_deliveries_per_adjudicated_unit
    assert (vd.numerator, vd.denominator, vd.pending, vd.unadjudicated, vd.status) == (1, 3, 1, 0, "estimated")
    assert vd.value == pytest.approx(1 / 3, abs=1e-4)
    assert (vd_adj.numerator, vd_adj.denominator, vd_adj.pending, vd_adj.unadjudicated, vd_adj.status) == (1, 2, 1, 0, "estimated")
    assert vd_adj.value == 0.5
    assert report.reconciliation.reconciled is True


def test_f3_observed_human_decisions_use_decisions_table_and_separate_escalations(tmp_path):
    db_alice = tmp_path / "f3_alice.db"
    _, cutoff_iso = _make_snapshot_fixture(db_alice, include_non_shipped=False)
    with closing(sqlite3.connect(db_alice)) as db, db:
        db.execute(
            "INSERT INTO decisions VALUES (?, '1', 'a1', 1, 'q1', 'Approve?', '[\"yes\"]', 'yes', 'Alice', ?, NULL)",
            (REPO_A, BASE_TS + 50.0),
        )
        db.execute(
            "INSERT INTO decisions VALUES (?, '1', 'a2', 1, 'q2', 'Late?', '[\"yes\"]', 'yes', 'Alice', 1701000000, NULL)",
            (REPO_A,),
        )
        db.execute(
            "INSERT INTO decisions VALUES (?, '1', 'a3', 1, 'q3', 'Bot?', '[\"yes\"]', 'yes', 'claude-bot', ?, NULL)",
            (REPO_A, BASE_TS + 60.0),
        )
    r_alice = eval_route_outcomes.from_snapshot(db_alice, projects=[REPO_A], cutoff=cutoff_iso)
    assert r_alice.overall.human_decisions.human_decisions == 1
    assert r_alice.overall.human_decisions.bot_answers == 1
    assert r_alice.overall.human_decisions.wakes == 0
    assert r_alice.units[0].human_decisions == 1

    db_esc = tmp_path / "f3_esc.db"
    _, cutoff_iso = _make_snapshot_fixture(db_esc, include_non_shipped=False)
    with closing(sqlite3.connect(db_esc)) as db, db:
        db.execute("INSERT INTO engine_decisions VALUES (?, '1', 'escalated', ?)", (REPO_A, BASE_TS + 50.0))
    r_esc = eval_route_outcomes.from_snapshot(db_esc, projects=[REPO_A], cutoff=cutoff_iso)
    assert r_esc.overall.human_decisions.human_decisions == 0
    assert r_esc.overall.human_decisions.wakes == 1
    assert r_esc.units[0].human_decisions == 0


def test_f4_overruled_finding_without_adjudication_preserves_unknown(tmp_path):
    db_path = tmp_path / "f4.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("INSERT INTO review_events VALUES (?, '1', 'c-9', 'overruled-finding')", (REPO_A,))
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    fb = report.overall.false_blocks
    assert (fb.numerator, fb.denominator, fb.unadjudicated, fb.status, fb.value) == (0, 0, 1, "unavailable", None)
    assert report.overall.distinct_findings == 1
    assert report.units[0].unadjudicated_findings == 1
    assert report.units[0].false_blocks == 0


def test_f5_first_approval_with_followup_requires_dated_filing_by_cutoff(tmp_path):
    reverted_no_filing = eval_route_outcomes.build(
        [_complete_row("1", post_ship_source="revert", filed_followup=False)],
        followups=[],
        cutoff=MATURE_CUTOFF,
    )
    assert reverted_no_filing.units[0].has_filed_followup is False
    assert reverted_no_filing.units[0].first_approval_bucket == "without-followup"
    assert reverted_no_filing.overall.first_approval_with_followup.numerator == 0
    assert reverted_no_filing.overall.first_approval_without_followup.numerator == 1

    post_cutoff_direct = eval_route_outcomes.build(
        [_complete_row("1", post_ship_source="clean-shipped", filed_followup=False)],
        followups=[{"repo": REPO_A, "ticket": "1", "status": "filed", "created_at": MATURE_CUTOFF + 100.0}],
        cutoff=MATURE_CUTOFF,
    )
    assert post_cutoff_direct.units[0].has_filed_followup is False
    assert post_cutoff_direct.units[0].first_approval_bucket == "without-followup"

    db_path = tmp_path / "f5.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("INSERT INTO followup_filings VALUES (?, '1', 555, 'filed', 1701000000)", (REPO_A,))
    r_snap = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert r_snap.units[0].has_filed_followup is False
    assert r_snap.units[0].first_approval_bucket == "without-followup"


def test_f6_mature_escapes_use_original_ship_time_and_ignore_repair_status():
    row = _complete_row("1", post_ship_source=None, shipped_at=BASE_TS)
    via_outcome = eval_route_outcomes.build(
        [row],
        post_ship_records=[post_ship.Outcome((REPO_A, "1"), BASE_TS + 100.0, True, True, False)],
        cutoff=BASE_TS + 200.0,
    )
    via_mapping = eval_route_outcomes.build(
        [row],
        post_ship_records=[{"project": REPO_A, "work_key": "1", "source": "revert", "shipped_at": BASE_TS}],
        cutoff=BASE_TS + 200.0,
    )
    assert (via_outcome.overall.mature_confirmed_escapes.numerator, via_outcome.overall.mature_confirmed_escapes.denominator) == (0, 0)
    assert (via_mapping.overall.mature_confirmed_escapes.numerator, via_mapping.overall.mature_confirmed_escapes.denominator) == (0, 0)
    assert via_outcome.units[0].escape_status == via_mapping.units[0].escape_status == "immature-escape"

    for repair_status in ("running", "failed"):
        repaired = eval_route_outcomes.build(
            [
                _complete_row("1", post_ship_source="revert", shipped_at=BASE_TS),
                _complete_row(
                    "2",
                    work_kind="repair",
                    repair_of="1",
                    status=repair_status,
                    post_ship_source=None,
                    first_review_verdict=None,
                ),
            ],
            cutoff=MATURE_CUTOFF,
        )
        assert repaired.units[0].mature_confirmed_escape is True
        assert repaired.units[0].escape_status == "reversion"
        assert (repaired.overall.mature_confirmed_escapes.numerator, repaired.overall.mature_confirmed_escapes.denominator) == (1, 1)


def test_f7_snapshot_attributes_linked_repair_to_original_unit(tmp_path):
    db_path = tmp_path / "f7.db"
    cutoff, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("INSERT INTO followup_filings VALUES (?, '1', 550, 'filed', ?)", (REPO_A, BASE_TS + 200.0))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '550', '4', 'fix: repair #101', 1, 'low', 'done', ?, ?, '4', '[\"lib/a.py\"]')",
            (REPO_A, BASE_TS + 200.0, cutoff - 60.0),
        )
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '4', 'building', ?)", (REPO_A, BASE_TS + 300.0))
        db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '4', 'merged', ?)", (REPO_A, BASE_TS + 500.0))
        db.execute("INSERT INTO ticket_state VALUES (?, '4', 'merged', ?)", (REPO_A, "c" * 40))
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, '4', 'build', 'done', ?, 'codex', 1, ?)",
            (_job(4), REPO_A, BASE_TS + 300.0, _routing(builder="codex", reviewer="claude")),
        )
        _expose(db, 4, "codex", "gpt-5.5", "medium", BASE_TS + 305.0)
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'codex-bot', 'codex', ?, ?, ?, 150.0, 2000, 0, 500, 0, 1.00, 0, NULL)",
            (_job(4), REPO_A, BASE_TS + 305.0, BASE_TS + 455.0),
        )
        db.execute("INSERT INTO verdict_heads VALUES (?, '4', 'c-4', ?, 'APPROVE', 1, ?)", (REPO_A, "c" * 40, BASE_TS + 480.0))
        db.execute("INSERT INTO ship_intents VALUES (?, '4', 'c-4')", (REPO_A,))

    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert report.reconciliation.reconciled is True
    assert report.overall.effective_units == 1
    assert report.overall.counts.assigned == 1
    assert report.overall.costs.distinct_attempts == 2
    assert report.overall.costs.repair_attempts == 1
    assert report.overall.wall_time.p50_seconds == pytest.approx(500.0)
    assert report.overall.active_time.p50_seconds == pytest.approx(190.0)
    assert report.units[0].work_keys == ("1", "4")
    assert report.units[0].verified_delivery is True
    assert report.units[0].mature_confirmed_escape is True


def test_f8_unknown_child_spend_keeps_total_incomplete(tmp_path):
    db_path = tmp_path / "f8.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("UPDATE job_telemetry SET cost_usd = 0.0 WHERE job_id = ?", (_job(1),))
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'sub-bot', 'unpriced', ?, ?, ?, 5.0, 100, 0, 10, 0, NULL, 0, ?)",
            (_job(99), REPO_A, BASE_TS + 20.0, BASE_TS + 25.0, _job(1)),
        )
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert report.reconciliation.reconciled is True
    assert report.overall.costs.known_tokens == 2610
    assert report.overall.costs.tokens_complete is True
    assert report.overall.costs.cost_complete is False
    assert report.overall.costs.unknown_price_attempts == 1
    assert report.overall.costs.total_cost_usd is None
    assert report.overall.costs.cost_per_verified_delivery_usd is None
    assert report.overall.costs.cost_per_verified_delivery_status == "unavailable"

    db_priced = tmp_path / "f8_priced_child.db"
    _, cutoff_iso = _make_snapshot_fixture(db_priced, include_non_shipped=False)
    with closing(sqlite3.connect(db_priced)) as db, db:
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'sub-bot', 'claude', ?, ?, ?, 10.0, 1000000, 0, 100000, 0, NULL, 0, ?)",
            (_job(98), REPO_A, BASE_TS + 20.0, BASE_TS + 30.0, _job(1)),
        )
    r_priced = eval_route_outcomes.from_snapshot(db_priced, projects=[REPO_A], cutoff=cutoff_iso)
    assert r_priced.overall.costs.cost_complete is True
    assert r_priced.overall.costs.cost_estimated_attempts == 1
    assert r_priced.overall.costs.total_cost_usd == pytest.approx(5.50)
    assert r_priced.overall.costs.cost_per_verified_delivery_status == "estimated"


def test_f9_preserves_assigned_vs_fallback_classification_when_model_detail_differs(tmp_path):
    db_path = tmp_path / "f9.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=True)
    traced = eval_route_trace.trace(db_path, REPO_A, cutoff=cutoff_iso)
    assert traced["attempts"][0]["route"] == "assigned"

    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert report.overall.fallback_units == 0
    assert all(unit.fell_back is False for unit in report.units)

    via_trace = eval_route_outcomes.build(
        [_complete_row("1", assigned_route=None, executed_route=None)],
        trace_attempts=[
            {
                "project": REPO_A,
                "ticket_id": "1",
                "role": "build",
                "attempt": 1,
                "retry": False,
                "requested": {"harness": "codex", "model": "unknown", "effort": "unknown"},
                "executed": {"harness": "codex", "model": "gpt-5.5", "effort": "medium"},
                "route": "assigned",
            }
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert via_trace.overall.fallback_units == 0
    assert via_trace.units[0].fell_back is False


def test_f1_job_crossing_cutoff_keeps_pending_assignment_and_marks_amounts_incomplete(tmp_path):
    db_path = tmp_path / "f1_cross.db"
    cutoff, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (cutoff - 10.0, _job(3)))
        db.execute("UPDATE job_exposure SET recorded_at = ? WHERE job_id = ?", (cutoff - 10.0, _job(3)))
        db.execute(
            "UPDATE job_telemetry SET started_at = ?, finished_at = NULL, elapsed_seconds = 10.0, "
            "tokens_in = 1000, tokens_out = 200, cost_usd = 0.50 WHERE job_id = ?",
            (cutoff - 10.0, _job(3)),
        )
    before = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert before.overall.counts.assigned == 3
    assert before.overall.counts.pending == 1
    assert before.overall.costs.cost_complete is True
    assert before.overall.costs.tokens_complete is True
    assert before.overall.costs.total_cost_usd == pytest.approx(3.50)
    assert before.overall.costs.total_tokens == 8700

    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (_job(3),))
        db.execute(
            "UPDATE job_telemetry SET finished_at = ?, elapsed_seconds = 20.0, "
            "tokens_in = 2000, cost_usd = 2.50 WHERE job_id = ?",
            (cutoff + 10.0, _job(3)),
        )
    after = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert after.reconciliation.reconciled is True
    assert after.overall.counts.assigned == 3
    assert after.overall.counts.pending == 1
    assert after.overall.costs.cost_complete is False
    assert after.overall.costs.tokens_complete is False
    assert after.overall.costs.active_complete is False
    assert after.overall.costs.total_cost_usd is None
    assert after.overall.costs.total_tokens is None
    assert after.overall.active_time.total_seconds is None
    assert after.overall.costs.known_cost_usd == pytest.approx(3.00)
    assert after.overall.costs.known_tokens == 7500
    assert after.overall.active_time.known_seconds == pytest.approx(100.0)
    assert after.overall.costs.cost_per_verified_delivery_usd is None
    assert after.overall.costs.tokens_per_verified_delivery is None
    assert after.reconciliation.known_cost_usd == pytest.approx(3.00)
    assert after.reconciliation.known_tokens == 7500

    # Also check running job whose live telemetry was updated after cutoff (updated_at > C, finished_at NULL).
    db_live = tmp_path / "f1_live_updated.db"
    cutoff_l, cutoff_l_iso = _make_snapshot_fixture(db_live, include_non_shipped=True)
    with closing(sqlite3.connect(db_live)) as db, db:
        db.execute("ALTER TABLE job_telemetry ADD COLUMN updated_at REAL")
        db.execute("UPDATE job_telemetry SET updated_at = finished_at WHERE finished_at IS NOT NULL")
        db.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (cutoff_l - 10.0, _job(3)))
        db.execute(
            "UPDATE job_telemetry SET started_at = ?, finished_at = NULL, updated_at = ?, "
            "elapsed_seconds = 15.0, tokens_in = 1500, cost_usd = 1.50 WHERE job_id = ?",
            (cutoff_l - 10.0, cutoff_l + 5.0, _job(3)),
        )
    live_after = eval_route_outcomes.from_snapshot(db_live, projects=[REPO_A], cutoff=cutoff_l_iso)
    assert live_after.reconciliation.reconciled is True
    assert live_after.overall.counts.assigned == 3
    assert live_after.overall.counts.pending == 1
    assert live_after.overall.costs.cost_complete is False
    assert live_after.overall.costs.tokens_complete is False
    assert live_after.overall.costs.known_cost_usd == pytest.approx(3.00)
    assert live_after.overall.costs.known_tokens == 7500

    # Direct build() path: row crossing cutoff freezes to pending with incomplete amounts.
    direct = eval_route_outcomes.build(
        [
            _complete_row("1", cost_usd=1.0, tokens=2500, active_seconds=40.0),
            _complete_row(
                "3",
                started_at=MATURE_CUTOFF - 10.0,
                finished_at=MATURE_CUTOFF + 10.0,
                active_seconds=20.0,
                tokens=2000,
                cost_usd=2.50,
                status="complete",
                first_review_verdict=None,
                post_ship_source=None,
            ),
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert direct.reconciliation.reconciled is True
    assert direct.overall.counts.assigned == 2
    assert direct.overall.counts.pending == 1
    assert direct.overall.costs.cost_complete is False
    assert direct.overall.costs.tokens_complete is False
    assert direct.overall.costs.known_cost_usd == pytest.approx(1.0)
    assert direct.overall.costs.known_tokens == 2500


@pytest.mark.parametrize(
    "ticket,state", [("1", "done"), ("3", "done"), ("3", "running")], ids=["shipped", "unshipped", "live"]
)
def test_snapshot_counts_crossing_retry_without_route_exposure(tmp_path, ticket, state):
    db_path = tmp_path / "retry.db"
    cutoff, cutoff_iso = _make_snapshot_fixture(db_path)
    start = BASE_TS + 60 if ticket == "1" else cutoff - 10
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, 'build', ?, ?, 'codex', 2, ?)",
            (_job(4), REPO_A, ticket, state, start, _routing(builder="codex")),
        )
        db.execute(
            "INSERT INTO job_telemetry (job_id, repo, started_at, finished_at) VALUES (?, ?, ?, ?)",
            (_job(4), REPO_A, start, cutoff + 1 if state == "done" else None),
        )

    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    unit = next(u for u in report.units if u.work_keys == (ticket,))
    assert report.reconciliation.reconciled
    assert unit.status == "pending"
    assert unit.distinct_attempts == 2
    assert unit.cost_usd is unit.tokens is unit.active_seconds is None
    assert unit.cost_usd_missing == unit.tokens_missing == unit.active_seconds_missing == 1


def test_f5_followup_respects_issue_created_date_and_does_not_infer_filing_from_repair(tmp_path):
    db_path = tmp_path / "f5_issue_date.db"
    cutoff, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("INSERT INTO followup_filings VALUES (?, '1', 550, 'filed', 1700000200)", (REPO_A,))
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '550', NULL, 'fix: follow up later', 1, 'low', 'open', ?, ?, NULL, '[]')",
            (REPO_A, cutoff + 10.0, cutoff + 20.0),
        )
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert report.units[0].has_filed_followup is False
    assert report.units[0].first_approval_bucket == "without-followup"
    assert report.overall.first_approval_with_followup.numerator == 0
    assert report.overall.first_approval_without_followup.numerator == 1

    # Direct build(): repair with filed_followup=False on both rows and followups=[] must not count as filed.
    repaired_no_filing = eval_route_outcomes.build(
        [
            _complete_row("1", post_ship_source="regression-fix", filed_followup=False),
            _complete_row(
                "2",
                work_kind="repair",
                repair_of="1",
                post_ship_source="clean-shipped",
                filed_followup=False,
                started_at=BASE_TS + 200.0,
                finished_at=BASE_TS + 400.0,
            ),
        ],
        followups=[],
        cutoff=MATURE_CUTOFF,
    )
    assert repaired_no_filing.units[0].repairs == 1
    assert repaired_no_filing.units[0].has_filed_followup is False
    assert repaired_no_filing.units[0].first_approval_bucket == "without-followup"
    assert repaired_no_filing.overall.first_approval_with_followup.numerator == 0
    assert repaired_no_filing.overall.first_approval_without_followup.numerator == 1

    # Direct build(): followups mapping with early created_at but post-cutoff issue_created_at is excluded.
    late_issue = eval_route_outcomes.build(
        [_complete_row("1", post_ship_source="clean-shipped", filed_followup=False)],
        followups=[
            {
                "repo": REPO_A,
                "ticket": "1",
                "status": "filed",
                "created_at": BASE_TS + 200.0,
                "issue_created_at": MATURE_CUTOFF + 10.0,
            }
        ],
        cutoff=MATURE_CUTOFF,
    )
    assert late_issue.units[0].has_filed_followup is False
    assert late_issue.units[0].first_approval_bucket == "without-followup"


def test_f10_reconciles_known_parent_spend_separately_from_incomplete_totals(tmp_path):
    db_path = tmp_path / "f10.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'sub-bot', 'unpriced', ?, ?, ?, 5.0, 100, 0, 10, 0, NULL, 0, ?)",
            (_job(99), REPO_A, BASE_TS + 20.0, BASE_TS + 25.0, _job(1)),
        )
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert report.reconciliation.reconciled is True
    assert report.reconciliation.known_cost_usd == pytest.approx(1.00)
    assert report.reconciliation.sum_assigned_route_cost_usd == pytest.approx(1.00)
    assert report.reconciliation.sum_executed_path_cost_usd == pytest.approx(1.00)
    assert report.reconciliation.sum_segment_cost_usd == pytest.approx(1.00)
    assert report.overall.costs.known_cost_usd == pytest.approx(1.00)
    assert report.overall.costs.total_cost_usd is None
    assert report.overall.costs.cost_complete is False
    assert report.overall.costs.cost_per_verified_delivery_usd is None
    assert report.overall.costs.cost_per_verified_delivery_status == "unavailable"
    assert report.units[0].known_cost_usd == pytest.approx(1.00)
    assert report.units[0].cost_usd is None

    # Child missing tokens and elapsed preserves parent known tokens and elapsed while marking totals incomplete.
    db_partial = tmp_path / "f10_partial.db"
    _, cutoff_iso = _make_snapshot_fixture(db_partial, include_non_shipped=False)
    with closing(sqlite3.connect(db_partial)) as db, db:
        db.execute(
            "INSERT INTO job_telemetry VALUES (?, 'sub-bot', 'codex', ?, ?, ?, NULL, NULL, NULL, NULL, 1, NULL, 0, ?)",
            (_job(97), REPO_A, BASE_TS + 20.0, BASE_TS + 25.0, _job(1)),
        )
    partial = eval_route_outcomes.from_snapshot(db_partial, projects=[REPO_A], cutoff=cutoff_iso)
    assert partial.reconciliation.reconciled is True
    assert partial.reconciliation.known_cost_usd == pytest.approx(1.00)
    assert partial.reconciliation.known_tokens == 2500
    assert partial.reconciliation.known_active_seconds == pytest.approx(40.0)
    assert partial.overall.costs.cost_complete is False
    assert partial.overall.costs.tokens_complete is False
    assert partial.overall.costs.active_complete is False
    assert partial.overall.costs.total_cost_usd is None
    assert partial.overall.costs.total_tokens is None
    assert partial.overall.active_time.total_seconds is None


def test_f11_human_decision_rate_excludes_pending_and_unadjudicated_answers(tmp_path):
    db_path = tmp_path / "f11.db"
    _, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO decisions VALUES (?, '3', 'a-p', 1, 'q-p', 'Continue?', '[\"yes\"]', 'yes', 'Alice', ?, NULL)",
            (REPO_A, BASE_TS + 440.0),
        )
    report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    hd = report.overall.human_decisions
    assert (hd.human_decisions, hd.units_with_human_decision, hd.denominator, hd.pending, hd.unadjudicated) == (
        0, 0, 2, 1, 0
    )
    assert hd.per_unit == 0.0
    assert hd.unit_share == 0.0
    for group in (*report.by_assigned_route.values(), *report.by_executed_path.values()):
        assert group.human_decisions.human_decisions == 0
        assert group.human_decisions.units_with_human_decision == 0
        if group.human_decisions.denominator > 0:
            assert group.human_decisions.per_unit == 0.0

    # Direct build(): events on pending or events_observed=False units are excluded from human_decisions rate.
    direct = eval_route_outcomes.build(
        [
            _complete_row("1", events_observed=True),
            _complete_row("2", events_observed=False),
            _complete_row("3", status="running", first_review_verdict=None, post_ship_source=None, events_observed=True),
        ],
        events=[
            {"repo": REPO_A, "ticket": "2", "actor": "human", "kind": "decision", "subject": "s-unadj"},
            {"repo": REPO_A, "ticket": "3", "actor": "human", "kind": "decision", "subject": "s-pend"},
        ],
        cutoff=MATURE_CUTOFF,
    )
    dhd = direct.overall.human_decisions
    assert (dhd.human_decisions, dhd.units_with_human_decision, dhd.denominator, dhd.pending, dhd.unadjudicated) == (
        0, 0, 1, 1, 1
    )
    assert dhd.per_unit == 0.0
    assert dhd.unit_share == 0.0


def test_f1_route_row_at_excludes_post_cutoff_assignments_and_spend(tmp_path):
    cutoff = BASE_TS + 10 * DAY
    row1 = eval_route_units.RouteRow(
        project=REPO_A,
        work_key="1",
        attempt_id="a-1",
        role="build",
        at=BASE_TS,
        assigned_route="codex",
        executed_route="codex",
        status="complete",
        cost_usd=1.0,
        tokens=100,
        active_seconds=30.0,
    )
    row2_post_at = eval_route_units.RouteRow(
        project=REPO_A,
        work_key="2",
        attempt_id="a-2",
        role="build",
        at=cutoff + 10.0,
        assigned_route="codex",
        executed_route="codex",
        status="failed",
        cost_usd=7.0,
        tokens=700,
        active_seconds=40.0,
    )
    post_ship_records = [
        {"project": REPO_A, "work_key": "1", "source": "clean-shipped", "shipped_at": BASE_TS + 60.0},
    ]

    before = eval_route_outcomes.build([row1], post_ship_records=post_ship_records, cutoff=cutoff)
    after = eval_route_outcomes.build([row1, row2_post_at], post_ship_records=post_ship_records, cutoff=cutoff)
    via_dict_at = eval_route_outcomes.build(
        [row1, {**row2_post_at.__dict__}], post_ship_records=post_ship_records, cutoff=cutoff
    )
    via_started_at = eval_route_outcomes.build(
        [row1, {**row2_post_at.__dict__, "at": None, "started_at": cutoff + 10.0}],
        post_ship_records=post_ship_records,
        cutoff=cutoff,
    )

    out_before = tmp_path / "before.json"
    out_after = tmp_path / "after.json"
    eval_route_outcomes.export(before, out_before)
    eval_route_outcomes.export(after, out_after)
    assert out_after.read_text(encoding="utf-8") == out_before.read_text(encoding="utf-8")

    for report in (before, after, via_dict_at, via_started_at):
        assert report.reconciliation.reconciled is True
        vd = report.overall.verified_deliveries_per_assigned_unit
        assert (vd.numerator, vd.denominator) == (1, 1)
        assert report.overall.costs.cost_per_verified_delivery_usd == pytest.approx(1.0)
        assert report.overall.costs.tokens_per_verified_delivery == pytest.approx(100.0)


def test_f5_undated_followup_filing_keeps_evidence_unknown_until_issue_or_filing_date(tmp_path):
    db_path = tmp_path / "f5_undated.db"
    cutoff, cutoff_iso = _make_snapshot_fixture(db_path, include_non_shipped=False)

    # 1. Pending filing queued before cutoff is not filed yet -> without-followup.
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO followup_filings VALUES (?, '1', NULL, 'pending', ?)",
            (REPO_A, BASE_TS + 90.0),
        )
    pending_report = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert pending_report.units[0].has_filed_followup is False
    assert pending_report.units[0].first_approval_bucket == "without-followup"
    assert (
        pending_report.overall.first_approval_with_followup.numerator,
        pending_report.overall.first_approval_with_followup.denominator,
        pending_report.overall.first_approval_with_followup.unadjudicated,
    ) == (0, 1, 0)
    assert (
        pending_report.overall.first_approval_without_followup.numerator,
        pending_report.overall.first_approval_without_followup.denominator,
        pending_report.overall.first_approval_without_followup.unadjudicated,
    ) == (1, 1, 0)

    # 2. Marked filed at C+10 with issue 550 (queue created_at unchanged), before feeder ingestion:
    #    no filing or issue observation date -> filing evidence stays unknown (unadjudicated), not with-followup.
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "UPDATE followup_filings SET status = 'filed', issue_number = 550 WHERE repo = ? AND ticket_id = '1'",
            (REPO_A,),
        )
    before_feeder = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert before_feeder.reconciliation.reconciled is True
    assert before_feeder.units[0].has_filed_followup is False
    assert before_feeder.units[0].first_approval_bucket == "unadjudicated"
    assert (
        before_feeder.overall.first_approval_with_followup.numerator,
        before_feeder.overall.first_approval_with_followup.denominator,
        before_feeder.overall.first_approval_with_followup.unadjudicated,
        before_feeder.overall.first_approval_with_followup.status,
    ) == (0, 0, 1, "unavailable")
    assert (
        before_feeder.overall.first_approval_without_followup.numerator,
        before_feeder.overall.first_approval_without_followup.denominator,
        before_feeder.overall.first_approval_without_followup.unadjudicated,
        before_feeder.overall.first_approval_without_followup.status,
    ) == (0, 0, 1, "unavailable")

    # 3. Feeder ingests issue 550 created at C+10 and seen at C+20 -> definitely post-cutoff -> without-followup.
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO feeder_items VALUES (?, '550', NULL, 'fix: later', 1, 'low', 'open', ?, ?, NULL, '[]')",
            (REPO_A, cutoff + 10.0, cutoff + 20.0),
        )
    after_feeder_late = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert after_feeder_late.units[0].has_filed_followup is False
    assert after_feeder_late.units[0].first_approval_bucket == "without-followup"
    assert (
        after_feeder_late.overall.first_approval_without_followup.numerator,
        after_feeder_late.overall.first_approval_without_followup.denominator,
        after_feeder_late.overall.first_approval_without_followup.unadjudicated,
    ) == (1, 1, 0)

    # 4. Pre-cutoff issue observation (seen_at <= C even without issue_created_at) proves filed by cutoff.
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "UPDATE feeder_items SET issue_created_at = NULL, seen_at = ? WHERE repo = ? AND issue = '550'",
            (cutoff - 30.0, REPO_A),
        )
    observed_pre_cutoff = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert observed_pre_cutoff.units[0].has_filed_followup is True
    assert observed_pre_cutoff.units[0].first_approval_bucket == "with-followup"

    # 5. Post-cutoff observation without issue_created_at keeps filing evidence unknown.
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "UPDATE feeder_items SET issue_created_at = NULL, seen_at = ? WHERE repo = ? AND issue = '550'",
            (cutoff + 30.0, REPO_A),
        )
    observed_post_cutoff = eval_route_outcomes.from_snapshot(db_path, projects=[REPO_A], cutoff=cutoff_iso)
    assert observed_post_cutoff.units[0].has_filed_followup is False
    assert observed_post_cutoff.units[0].first_approval_bucket == "unadjudicated"

    # 6. Explicit filed_at <= cutoff on followup_filings proves filed by cutoff even without feeder row.
    db_filed_at = tmp_path / "f5_filed_at.db"
    cutoff_f, cutoff_f_iso = _make_snapshot_fixture(db_filed_at, include_non_shipped=False)
    with closing(sqlite3.connect(db_filed_at)) as db, db:
        db.execute("ALTER TABLE followup_filings ADD COLUMN filed_at REAL")
        db.execute(
            "INSERT INTO followup_filings (repo, ticket_id, issue_number, status, created_at, filed_at) "
            "VALUES (?, '1', 551, 'filed', ?, ?)",
            (REPO_A, BASE_TS + 90.0, BASE_TS + 120.0),
        )
    with_filed_at = eval_route_outcomes.from_snapshot(db_filed_at, projects=[REPO_A], cutoff=cutoff_f_iso)
    assert with_filed_at.units[0].has_filed_followup is True
    assert with_filed_at.units[0].first_approval_bucket == "with-followup"

    # 7. Direct build() path: queued_at without filing/observation date keeps evidence unknown at cutoff.
    direct_unknown = eval_route_outcomes.build(
        [_complete_row("1", post_ship_source="clean-shipped", filed_followup=False)],
        followups=[{"repo": REPO_A, "ticket": "1", "status": "filed", "queued_at": BASE_TS + 90.0}],
        cutoff=MATURE_CUTOFF,
    )
    assert direct_unknown.units[0].has_filed_followup is False
    assert direct_unknown.units[0].first_approval_bucket == "unadjudicated"
    assert direct_unknown.overall.first_approval_with_followup.unadjudicated == 1
    assert direct_unknown.overall.first_approval_without_followup.unadjudicated == 1


def test_f12_post_cutoff_trace_gaps_do_not_corrupt_frozen_route_costs():
    cutoff = BASE_TS + 10 * DAY
    row = _complete_row("1", cost_usd=1.0, tokens=100)
    later_unmatched = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "review",
        "attempt": 1,
        "route": "missing-execution",
        "at": cutoff + 10.0,
    }
    later_matched = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "build",
        "attempt": 1,
        "route": "missing-execution",
        "at": cutoff + 10.0,
    }
    later_matched_fallback = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "build",
        "attempt": 1,
        "route": "fallback",
        "at": cutoff + 10.0,
    }

    baseline = eval_route_outcomes.build([row], cutoff=cutoff)
    with_unmatched = eval_route_outcomes.build([row], trace_attempts=[later_unmatched], cutoff=cutoff)
    with_matched = eval_route_outcomes.build([row], trace_attempts=[later_matched], cutoff=cutoff)
    with_fallback = eval_route_outcomes.build([row], trace_attempts=[later_matched_fallback], cutoff=cutoff)

    assert with_unmatched == baseline
    assert with_matched == baseline
    assert with_fallback == baseline
    for report in (baseline, with_unmatched, with_matched, with_fallback):
        assert report.reconciliation.reconciled is True
        assert report.overall.verified_deliveries == 1
        assert report.overall.costs.distinct_attempts == 1
        assert report.overall.costs.missing_execution_attempts == 0
        assert report.overall.costs.cost_per_verified_delivery_usd == pytest.approx(1.0)
        assert report.overall.costs.cost_per_verified_delivery_status == "measured"
        assert report.overall.costs.tokens_per_verified_delivery == pytest.approx(100.0)
        assert report.overall.costs.tokens_per_verified_delivery_status == "measured"


def test_f12_in_window_trace_gaps_order_dedup_boundaries_and_undated_format():
    cutoff = BASE_TS + 10 * DAY
    row = _complete_row("1", cost_usd=1.0, tokens=100)
    baseline = eval_route_outcomes.build([row], cutoff=cutoff)

    in_window_unmatched = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "review",
        "attempt": 1,
        "route": "missing-execution",
        "at": cutoff - 10.0,
    }
    in_window_matched = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "build",
        "attempt": 1,
        "route": "missing-execution",
        "at": cutoff - 10.0,
    }
    later_review_2 = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "review",
        "attempt": 2,
        "route": "missing-execution",
        "at": cutoff + 10.0,
    }
    later_matched = {
        "project": REPO_A,
        "ticket_id": "1",
        "role": "build",
        "attempt": 1,
        "route": "missing-execution",
        "at": cutoff + 10.0,
    }

    for traces in (
        [in_window_unmatched],
        [in_window_matched],
        [in_window_unmatched, later_review_2],
        [later_review_2, in_window_unmatched],
        [in_window_unmatched, later_matched],
        [later_matched, in_window_unmatched],
        [in_window_matched, later_review_2],
        [later_review_2, in_window_matched],
        [in_window_unmatched, dict(in_window_unmatched)],
        [in_window_matched, dict(in_window_matched)],
    ):
        report = eval_route_outcomes.build([row], trace_attempts=traces, cutoff=cutoff)
        assert report.reconciliation.reconciled is True
        assert report.overall.verified_deliveries == 1
        assert report.overall.costs.missing_execution_attempts == 1
        assert report.overall.costs.cost_complete is False
        assert report.overall.costs.tokens_complete is False
        assert report.overall.costs.cost_per_verified_delivery_usd is None
        assert report.overall.costs.cost_per_verified_delivery_status == "unavailable"
        assert report.overall.costs.tokens_per_verified_delivery is None
        assert report.overall.costs.tokens_per_verified_delivery_status == "unavailable"

    assert eval_route_outcomes.build(
        [row], trace_attempts=[in_window_unmatched, later_matched], cutoff=cutoff
    ) == eval_route_outcomes.build(
        [row], trace_attempts=[later_matched, in_window_unmatched], cutoff=cutoff
    )

    for ts_fields in (
        {"at": cutoff},
        {"started_at": cutoff},
        {"finished_at": cutoff},
        {"started_at": cutoff - 10.0, "finished_at": cutoff + 10.0},
        {},
    ):
        trace_entry = {
            "project": REPO_A,
            "ticket_id": "1",
            "role": "review",
            "attempt": 1,
            "route": "missing-execution",
            **ts_fields,
        }
        report = eval_route_outcomes.build([row], trace_attempts=[trace_entry], cutoff=cutoff)
        assert report.overall.costs.missing_execution_attempts == 1
        assert report.overall.costs.cost_per_verified_delivery_usd is None
        assert report.overall.costs.tokens_per_verified_delivery is None

    wrapped_undated = eval_route_outcomes.build(
        [row],
        trace_attempts={
            "project": REPO_A,
            "attempts": [{"ticket_id": "1", "role": "review", "attempt": 1, "route": "missing-execution"}],
        },
        cutoff=cutoff,
    )
    assert wrapped_undated.overall.costs.missing_execution_attempts == 1
    assert wrapped_undated.overall.costs.cost_per_verified_delivery_usd is None
    assert wrapped_undated.overall.costs.tokens_per_verified_delivery is None

    for post_ts_fields in (
        {"at": eval_corpus._iso(cutoff + 10.0)},
        {"started_at": cutoff + 10.0},
        {"created_at": cutoff + 10.0},
        {"finished_at": cutoff + 10.0},
        {"completed_at": cutoff + 10.0},
    ):
        trace_entry = {
            "project": REPO_A,
            "ticket_id": "1",
            "role": "review",
            "attempt": 1,
            "route": "missing-execution",
            **post_ts_fields,
        }
        assert eval_route_outcomes.build([row], trace_attempts=[trace_entry], cutoff=cutoff) == baseline
