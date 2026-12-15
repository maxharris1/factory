import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from itertools import combinations_with_replacement, product
from pathlib import Path

import pytest

from lib import eval_qa_fix_wait
from lib.dispatch.schema import StateSchema
from lib.queue import SQLiteJobQueue

PROJECT = "acme/widgets"
H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
T0 = 1_796_000_000.0
SINCE, UNTIL = "2026-11-30T00:00:00Z", "2026-12-31T00:00:00Z"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qa_fix_wait.py"


class Snapshot:
    def __init__(self, path: Path):
        self.path = path
        queue = SQLiteJobQueue(path, clock=lambda: T0)
        StateSchema(state_path=path, connect=queue.connect).initialize()
        self.connect = queue.connect

    def _write(self, sql: str, *args: object) -> None:
        with closing(self.connect()) as db, db:
            db.execute(sql, args)

    def verdict(self, comment, *, head=H1, at=0, ticket="7", repo=PROJECT, verdict="REVISE",
                handled=60, outcome="queued-review-fix", handled_as=None):
        self._write("INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, review_round, posted_at, verdict)"
                    " VALUES (?, ?, ?, ?, 1, ?, ?)", repo, ticket, comment, head, T0 + at, verdict)
        if handled is not None:
            self._write("INSERT INTO handled_times VALUES (?, ?, ?, ?)", repo, ticket, comment, T0 + handled)
            self._write("INSERT INTO handled_comments VALUES (?, ?, ?, ?)", repo, ticket, comment,
                        handled_as or outcome or "stale-revise")
        if outcome is not None and handled is not None and handled_as is None:
            self._write("INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
                        repo, ticket, comment, outcome)

    def qa(self, run_id, *, head=H1, start=0, finish=None, result=None, attempt=1, round=1, ticket="7",
           repo=PROJECT, lanes=(), state=None, job="qa-job"):
        state = state or ("running" if finish is None else "reported")
        self._write("INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, attempt, scope, runner, arm, job_id, state,"
                    " result, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, 'full', 'codex', 'primary', ?, ?, ?, ?, ?)",
                    run_id, repo, ticket, head, round, attempt, job, state, result, T0 + start,
                    None if finish is None else T0 + finish)
        for lane_attempt in lanes:
            self._write("INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha,"
                        " base_commit, runner, state, attempt, started_at) VALUES"
                        " (?, ?, 'qa-job', 1, 'head', 1, '[]', ?, 'base', 'codex', 'reported', ?, ?)",
                        f"{run_id}-{lane_attempt}", run_id, head, lane_attempt, T0 + start)

    def lane(self, run_id, slice, start, finish, *, head=H1):
        self._write("INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha,"
                    " base_commit, runner, state, attempt, started_at, finished_at) VALUES"
                    " (?, ?, 'qa-job', ?, 'head', ?, '[]', ?, 'base', 'codex', 'reported', 1, ?, ?)",
                    f"{run_id}-s{slice}", run_id, slice, slice, head, T0 + start,
                    None if finish is None else T0 + finish)

    def job(self, job_id, comment, created, finished, *, action, recipient, repo=PROJECT, ticket="7",
            head=H1, attempt=1, timeout=3600):
        self._write("INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,"
                    " timeout_seconds, generation, attempt, head, state, created_at, last_activity_at, finished_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
                    job_id, job_id, repo, ticket, action, recipient, comment, timeout, attempt, head,
                    "running" if finished is None else "done", T0 + created, T0 + created,
                    None if finished is None else T0 + finished)

    def fix(self, job_id, comment, *, created, finished=None, attempt=1, head=H1, ticket="7", requeues=(),
            event="requeued"):
        self.job(job_id, comment, created, finished, action="fix", recipient="claude",
                 ticket=ticket, head=head, attempt=attempt)
        for at in requeues:
            self._write("INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail,"
                        " recorded_at) VALUES (?, ?, ?, 'fix', 'claude', ?, '', ?)",
                        job_id, PROJECT, ticket, event, T0 + at)

    def worker(self, job, created, placed, finished, *, action="build", recipient="claude"):
        self.job(job, "other", created, finished, action=action, recipient=recipient, repo="other/project")
        if placed is not None:
            self._write("CREATE TABLE IF NOT EXISTS account_placements"
                        " (job_id TEXT, account TEXT, harness TEXT, device TEXT, placed_at REAL)")
            self._write("INSERT INTO account_placements VALUES (?, 'account', ?, 'mac', ?)",
                        job, recipient, T0 + placed)

    def ci(self, job, queued, done, *, head=H1):
        self._write("INSERT INTO ci_job_history (repo, ticket_id, job_id, head, queued_at, completed_at, seen_at)"
                    " VALUES (?, '7', ?, ?, ?, ?, ?)", PROJECT, job, head, T0 + queued, T0 + done, T0 + done)


@pytest.fixture
def snap(tmp_path):
    return Snapshot(tmp_path / "orch.db")


def _collect(snap, until=UNTIL):
    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, until)
    return result["counts"], {review["comment_id"]: review for review in result["reviews"]}


def test_join_keys_by_project_work_head_and_run(snap):
    snap.verdict("r1", at=0)
    snap.verdict("r2", at=10, ticket="8")
    snap.verdict("r3", at=20)
    snap.verdict("elsewhere", at=0, repo="acme/other")
    snap.qa("run-7", start=-300, finish=3000, result="PASS")
    snap.qa("run-8", ticket="8", start=-300, finish=3000, result="FAIL")
    snap.qa("old", start=-900, finish=-600, result="PASS", state="stale")
    snap.qa("other", start=-300, finish=3000, repo="acme/other")
    snap.fix("f1", "r1", created=3100, finished=4000)
    snap.fix("f2", "r2", created=3100, finished=4000, ticket="8")

    counts, reviews = _collect(snap)

    assert [run["run_id"] for run in reviews["r1"]["qa_runs"]] == ["run-7"]
    assert [run["run_id"] for run in reviews["r2"]["qa_runs"]] == ["run-8"]
    assert [run["run_id"] for run in reviews["r3"]["qa_runs"]] == ["run-7"]
    assert "elsewhere" not in reviews
    assert reviews["r1"]["status"] == "joined"
    assert reviews["r3"]["status"] == "undispatched"
    assert counts["qa_runs"] == 2
    assert counts["duplicate_reviews"] == 1
    assert counts["fix_jobs"] == 2


def test_duplicates_and_restarts_count_separately(snap):
    snap.verdict("r1")
    snap.qa("a", start=0, finish=600, result="PASS", lanes=(1, 2), state="stale")
    snap.qa("b", start=700, finish=1200, result="PASS", state="stale")
    snap.qa("c", start=1300, finish=1800, result="PASS", attempt=2)
    snap.fix("f1", "r1", created=2000, finished=2100, requeues=(2050,))
    snap.fix("f1-retry", "r1", created=2200, finished=2400, attempt=2)
    snap.fix("f1-dup", "r1", created=2300, finished=2500)

    counts, reviews = _collect(snap)

    assert reviews["r1"]["status"] == "joined"
    assert {key: counts[key] for key in (
        "qa_runs", "duplicate_qa_runs", "qa_restarts", "lane_retries",
        "fix_jobs", "duplicate_fix_jobs", "fix_restarts",
    )} == {
        "qa_runs": 3, "duplicate_qa_runs": 1, "qa_restarts": 1, "lane_retries": 1,
        "fix_jobs": 3, "duplicate_fix_jobs": 1, "fix_restarts": 2,
    }


def test_later_head_stale_verdict_late_result_and_unfinished_stay_distinct(snap):
    snap.verdict("stale", at=0, outcome=None)
    snap.verdict("capped", at=5, outcome="capped-review")
    snap.verdict("late", at=10)
    snap.qa("slow", start=0, finish=4000, result="FAIL")
    snap.fix("f-late", "late", created=3000)
    snap.verdict("moved", at=0, ticket="8")
    snap.qa("newer", ticket="8", head=H2, start=500, finish=900, result="PASS")
    snap.verdict("open", at=0, ticket="9")
    snap.qa("running", ticket="9", start=0)
    snap.verdict("waiting", at=0, ticket="10", handled=None)

    counts, reviews = _collect(snap)

    assert {comment: review["status"] for comment, review in reviews.items()} == {
        "stale": "stale-verdict", "capped": "not-eligible", "late": "joined",
        "moved": "later-head", "open": "unfinished-qa", "waiting": "unaccepted",
    }
    assert reviews["moved"]["later_heads"] == (H2,)
    assert reviews["moved"]["qa_runs"] == ()
    assert {key: counts[key] for key in (
        "late_results", "unfinished_qa_runs", "unfinished_fix_jobs", "later_heads",
    )} == {"late_results": 1, "unfinished_qa_runs": 1, "unfinished_fix_jobs": 1, "later_heads": 1}
    assert sum(counts["statuses"].values()) == counts["reviews"] == 6


def test_fix_on_another_head_is_not_the_reviews_dispatch(snap):
    snap.verdict("r1")
    snap.qa("a", finish=95, result="PASS")
    snap.fix("wrong", "r1", created=60, finished=80, head=H2)

    counts, reviews = _collect(snap)

    assert reviews["r1"]["status"] == "later-head"
    assert reviews["r1"]["later_heads"] == (H2,)
    assert reviews["r1"]["fix_jobs"] == ()
    assert (counts["fix_jobs"], counts["late_results"]) == (0, 0)


def test_head_moved_after_fix_stays_identifiable_and_cancel_is_no_result(snap):
    snap.verdict("r1", at=0)
    snap.qa("a", start=0, finish=1691, state="cancelled")
    snap.fix("f1", "r1", created=1631, finished=1680)
    snap.verdict("r2", at=1691, head=H2, handled=None)
    snap.qa("b", head=H2, start=1691)

    counts, reviews = _collect(snap)

    assert reviews["r1"]["status"] == "joined"
    assert reviews["r1"]["later_heads"] == ()
    assert reviews["r1"]["later_heads_after_fix"] == (H2,)
    assert (counts["later_heads"], counts["later_heads_after_fix"]) == (0, 1)
    assert counts["late_results"] == 0


def test_duplicate_verdict_or_rerun_on_an_old_head_is_no_move(snap):
    snap.verdict("r1", at=0)
    snap.fix("f1", "r1", created=60, finished=100)
    snap.verdict("r2", at=200, head=H2)
    snap.fix("f2", "r2", created=260, head=H2)
    snap.verdict("dup", at=300, handled_as="duplicate-verdict")
    snap.verdict("stale", at=310, outcome=None)
    snap.qa("rerun", start=320, finish=400, result="PASS")

    counts, reviews = _collect(snap)

    assert reviews["r1"]["later_heads_after_fix"] == (H2,)
    assert (reviews["r2"]["later_heads"], reviews["r2"]["later_heads_after_fix"]) == ((), ())
    assert (counts["later_heads"], counts["later_heads_after_fix"]) == (0, 1)


@pytest.mark.parametrize(("verdict", "handled_as"), [
    ("APPROVE", "stale-approve"), ("BLOCKED", "stale-blocked"), ("REVISE", "stale-revise")])
def test_stale_verdict_on_an_unseen_head_is_no_move(snap, verdict, handled_as):
    snap.verdict("r1", at=0)
    snap.fix("f1", "r1", created=60, finished=100)
    snap.qa("b", head=H2, start=200, finish=300, result="PASS")
    snap.verdict("v2", at=400, head=H3, verdict=verdict, handled_as=handled_as)

    counts, reviews = _collect(snap)

    assert reviews["r1"]["later_heads_after_fix"] == (H2,)
    assert counts["later_heads_after_fix"] == 1


def test_a_head_and_its_prefix_are_one_later_head(snap):
    snap.verdict("r1", at=0)
    snap.fix("f1", "r1", created=60, finished=100)
    snap.qa("b", head=H2, start=150, finish=190, result="PASS")
    snap.verdict("r2", at=200, head=H2[:9], handled=None)

    counts, reviews = _collect(snap)

    assert reviews["r1"]["later_heads_after_fix"] == (H2,)
    assert counts["later_heads_after_fix"] == 1


def test_late_result_counts_once_per_run(snap):
    snap.verdict("r1", at=0)
    snap.verdict("r2", at=65)
    snap.qa("a", start=0, finish=230, result="PASS")
    snap.fix("f1", "r1", created=60, finished=100)
    snap.fix("f2", "r2", created=90, finished=120)

    counts, _ = _collect(snap)

    assert (counts["qa_runs"], counts["late_results"]) == (1, 1)


def test_recorded_duplicate_verdict_is_a_duplicate_review(snap):
    snap.verdict("r1", at=0)
    snap.verdict("dup", at=30, handled_as="duplicate-verdict")
    snap.fix("f1", "r1", created=60, finished=100)

    counts, reviews = _collect(snap)

    assert reviews["dup"]["status"] == "duplicate"
    assert counts["duplicate_reviews"] == 1


@pytest.mark.parametrize("event", ["requeued-link-drop", "released-unstarted", "requeued-usage-limit"])
def test_same_job_requeue_events_are_restarts(snap, event):
    snap.verdict("r1")
    snap.fix("f1", "r1", created=60, finished=300, requeues=(120,), event=event)

    counts, _ = _collect(snap)

    assert (counts["fix_jobs"], counts["fix_restarts"]) == (1, 1)


def test_rows_at_or_after_until_are_ignored(snap):
    snap.verdict("r1", at=0)
    snap.qa("a", start=0, finish=7200, result="FAIL")
    snap.fix("f1", "r1", created=7300)
    snap.verdict("after", at=7200)

    until = datetime.fromtimestamp(T0 + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts, reviews = _collect(snap, until=until)

    assert list(reviews) == ["r1"]
    assert reviews["r1"]["status"] == "unfinished-qa"
    assert reviews["r1"]["qa_runs"][0]["result"] is None
    assert reviews["r1"]["fix_jobs"] == ()
    assert counts["fix_jobs"] == 0


def test_snapshot_without_review_tables_is_refused(tmp_path):
    path = tmp_path / "empty.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE jobs (id TEXT)")
    with pytest.raises(eval_qa_fix_wait.EvalQaFixWaitError, match="verdict_heads"):
        eval_qa_fix_wait.collect(path, PROJECT, SINCE, UNTIL)


def _partition(snap, slots=1):
    return eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": slots})["partition"]


def test_partition_same_timestamps_different_free_workers(snap):
    snap.verdict("r")
    snap.qa("qa", start=-100, finish=360, result="PASS")
    snap.fix("fix", "r", created=400)
    snap.worker("plan", 0, 50, None, action="plan")
    snap.worker("review", 0, 0, None, action="review")
    snap.worker("elsewhere", 0, 0, None, recipient="codex")

    assert _partition(snap, 1) == dict(overlap=300, qa_only=0, other_blocker=0, no_capacity=300, unknown=0)
    assert _partition(snap, 2) == dict(overlap=300, qa_only=300, other_blocker=0, no_capacity=0, unknown=0)
    assert eval_qa_fix_wait.collect(snap.path, PROJECT)["partition"] == dict(
        overlap=300, qa_only=0, other_blocker=0, no_capacity=0, unknown=300)


def test_partition_unions_runs_and_blockers_and_clips_missing_placement(snap):
    snap.verdict("r")
    snap.qa("a", start=-10, finish=190, state="stale")
    snap.qa("retry", start=150, finish=300, attempt=2, state="stale")
    snap.qa("b", start=320, finish=400)
    snap.fix("fix", "r", created=410)
    snap.worker("busy", 0, 90, 240)
    snap.worker("missing", 260, None, 360)
    snap.ci("pending", 100, 140, head=H1[:9])
    snap.ci("also", 130, 160)
    snap.ci("unrelated", 0, 400, head=H2)
    for state, at in [("review", 0), ("blocked", 150), ("awaiting-ok", 180)]:
        snap._write("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at, source)"
                    " VALUES (?, '7', ?, ?, 'test')", PROJECT, state, T0 + at)

    assert _partition(snap) == dict(overlap=320, qa_only=90, other_blocker=80, no_capacity=70, unknown=80)


@pytest.mark.parametrize(("queued", "started", "completed", "blocked", "unknown"), [
    (None, T0 + 100, T0 + 150, 50, 0),
    (T0 + 100, T0 + 120, T0 + 250, 100, 0),
    (None, T0 + 100, T0 + 300, 100, 0),
    (T0 + 100, None, None, 100, 0),
    (T0 + 250, None, None, 0, 0),
    (None, None, T0 + 150, 0, 150),
    (None, None, None, 0, 0),
])
def test_partition_ci_after_later_poll(snap, queued, started, completed, blocked, unknown):
    snap.verdict("r", handled=0)
    snap.qa("qa", finish=200)
    snap.fix("fix", "r", created=200)
    snap._write("INSERT INTO ci_job_history (repo, ticket_id, job_id, head, queued_at, started_at, completed_at, seen_at)"
                " VALUES (?, '7', 'ci', ?, ?, ?, ?, ?)", PROJECT, H1, queued, started, completed, T0 + 300)

    until = datetime.fromtimestamp(T0 + 250, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, until, slots={"claude": 1})
    expected = dict(overlap=200, qa_only=200 - blocked - unknown, other_blocker=blocked, no_capacity=0, unknown=unknown)
    assert result["reviews"][0]["partition"] == result["partition"] == expected


def test_partition_comment_only_cannot_establish_idle_time(snap):
    snap.verdict("r", handled=300)
    snap.verdict("later", at=450, verdict="APPROVE", handled=500)
    assert _partition(snap) == dict(overlap=0, qa_only=0, other_blocker=0, no_capacity=0, unknown=0)


def test_partition_same_work_counts_shared_seconds_once(snap):
    snap.verdict("r1", handled=10)
    snap.verdict("r2", at=15, handled=30)
    snap.qa("qa", finish=100)
    snap.fix("f1", "r1", created=100)
    snap.fix("f2", "r2", created=110)
    snap.verdict("other", ticket="9", handled=10)
    snap.qa("independent", finish=100, ticket="9")
    snap.fix("f3", "other", created=100, ticket="9")
    assert _partition(snap)["qa_only"] == 180


def test_partition_dispatch_before_handled_uses_verdict_clock_and_recorded_timeout(snap):
    snap.verdict("r", at=30, handled=632)
    snap.qa("late", start=0, finish=800, result="FAIL")
    snap.fix("fix", "r", created=631)
    assert _partition(snap)["unknown"] == 601
    snap.job("qa-job", "ready", 0, 800, action="qa", recipient="qa", timeout=600)
    assert _partition(snap) == dict(overlap=601, qa_only=600, other_blocker=0, no_capacity=0, unknown=1)


def test_partition_sums_to_overlap(snap):
    snap.verdict("r", handled=1)
    snap.qa("qa", finish=5)
    snap.fix("f", "r", created=5)
    with closing(snap.connect()) as db:
        review, = eval_qa_fix_wait.join(db, PROJECT, None, None)
    run, = review.qa_runs
    for pair in product(combinations_with_replacement(range(7), 2), repeat=2):
        runs = tuple(replace(run, run_id=str(i), started_at=T0 + a, finished_at=T0 + b)
                     for i, (a, b) in enumerate(pair))
        spans = eval_qa_fix_wait.partition(replace(review, qa_runs=runs), (), (), 1, T0 + 10)
        expected = sum(any(a <= second < b for a, b in pair) for second in range(1, 5))
        assert sum(span.end - span.start for span in spans) == expected


def test_partition_missing_history_cannot_rule_out_blockers(snap):
    snap.verdict("r")
    snap.qa("qa", finish=100)
    snap.fix("f", "r", created=100)
    snap._write("DROP TABLE ci_job_history")
    assert _partition(snap)["unknown"] == 40


def test_partition_missing_fix_and_later_head_never_establish_idle_time(snap):
    snap.verdict("r")
    snap.qa("qa", finish=100)
    assert _partition(snap)["unknown"] == 40
    snap.qa("newer", head=H2, start=80, finish=150)
    snap.fix("f", "r", created=100)
    assert _partition(snap)["unknown"] == 40


def _what_if(snap, slots=1):
    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": slots})
    return result["what_if"], {review["comment_id"]: review for review in result["reviews"]}


def _lower(what_if, key):
    waits = {wait: what_if[wait]["lower"][key] for wait in ("5m", "10m", "20m")}
    return {"unchanged": what_if["unchanged"][key], **waits}


def test_what_if_unchanged_is_observed_and_waits_recover_only_qa_only_time(snap):
    snap.verdict("r", handled=3000)
    snap.qa("qa", start=-100, finish=3000, result="PASS")
    snap.fix("f", "r", created=3000)

    what_if, reviews = _what_if(snap)

    assert reviews["r"]["dispatch"]["unchanged"] == T0 + 3000
    assert _lower(what_if, "recovered_seconds") == {"unchanged": 0, "5m": 2700, "10m": 2400, "20m": 1800}
    assert _lower(what_if, "credited_results") == {"unchanged": 1, "5m": 0, "10m": 0, "20m": 0}
    assert _lower(what_if, "supersession_unknown") == {"unchanged": 0, "5m": 1, "10m": 1, "20m": 1}
    assert _lower(what_if, "superseded_results") == {"unchanged": 0, "5m": 0, "10m": 0, "20m": 0}
    assert _lower(what_if, "estimated_duplicated_run_seconds") == {
        "unchanged": 0, "5m": 2700, "10m": 2400, "20m": 1800}
    assert what_if["5m"]["upper"] == what_if["5m"]["lower"]


def test_what_if_carries_dispatch_latency_after_a_timed_out_gate(snap):
    snap.verdict("r", handled=2760)
    snap.qa("qa", start=-100, finish=4000, result="FAIL")
    snap.job("qa-job", "ready", -100, 4000, action="qa", recipient="qa", timeout=2700)
    snap.fix("f", "r", created=2760)

    what_if, reviews = _what_if(snap)

    assert reviews["r"]["dispatch"]["5m"]["lower"] == T0 + 360
    assert _lower(what_if, "recovered_seconds") == {"unchanged": 0, "5m": 2400, "10m": 2100, "20m": 1500}
    assert _lower(what_if, "delayed_findings") == {"unchanged": 1, "5m": 1, "10m": 1, "20m": 1}
    snap.ci("pending", 2700, 2760)
    what_if, _ = _what_if(snap)
    assert what_if["5m"]["upper"]["recovered_seconds"] == 0


def test_what_if_late_product_fail_is_a_delayed_finding_and_rerun_risk(snap):
    snap.verdict("r", handled=900)
    snap.qa("qa", start=-100, finish=900, result="FAIL")
    snap.fix("f", "r", created=900)
    snap.verdict("drift", ticket="8", handled=900)
    snap.qa("drifted", ticket="8", start=-100, finish=900, result="FAIL")
    snap._write("UPDATE qa_runs SET cause = 'drift' WHERE run_id = 'drifted'")
    snap.fix("f8", "drift", created=900, ticket="8")

    what_if, _ = _what_if(snap)

    assert _lower(what_if, "delayed_findings") == {"unchanged": 0, "5m": 1, "10m": 1, "20m": 0}
    assert _lower(what_if, "rerun_risks") == {"unchanged": 0, "5m": 1, "10m": 1, "20m": 0}
    assert _lower(what_if, "late_results") == {"unchanged": 0, "5m": 2, "10m": 2, "20m": 0}


def test_what_if_rejected_head_qa_never_credits_the_newer_head(snap):
    snap.verdict("r1", handled=3000)
    snap.qa("old", start=-100, finish=3000, result="PASS")
    snap.fix("f1", "r1", created=3000, finished=3400)
    snap.verdict("r2", at=3600, head=H2, handled=5000)
    snap.qa("new", head=H2, start=3500, finish=5000, result="FAIL")
    snap.fix("f2", "r2", created=5000, head=H2)

    what_if, reviews = _what_if(snap)

    assert [run["run_id"] for run in reviews["r2"]["qa_runs"]] == ["new"]
    assert reviews["r2"]["dispatch"]["5m"]["lower"] == T0 + 3900
    assert reviews["r1"]["dispatch"]["5m"]["lower"] == T0 + 300
    assert (what_if["5m"]["lower"]["credited_results"], what_if["5m"]["lower"]["superseded_results"]) == (0, 1)
    assert what_if["5m"]["lower"]["delayed_findings"] == 1


def test_what_if_approval_or_another_gate_gets_no_earlier_dispatch(snap):
    snap.verdict("approved", handled=3000)
    snap.verdict("ok", at=200, verdict="APPROVE", outcome=None, handled_as="approved")
    snap.qa("qa", start=-100, finish=3000, result="PASS")
    snap.fix("f", "approved", created=3000)
    snap.verdict("answered", ticket="8", handled=3000, outcome="answered-fix")
    snap.qa("qa8", ticket="8", start=-100, finish=3000, result="PASS")
    snap.fix("f8", "answered", created=3000, ticket="8")
    snap.verdict("ci", ticket="9", handled=3000)
    snap.qa("qa9", ticket="9", start=-100, finish=3000, result="PASS")
    snap.fix("f9", "ci", created=3000, ticket="9")
    snap._write("INSERT INTO ci_job_history (repo, ticket_id, job_id, head, queued_at, completed_at, seen_at)"
                " VALUES (?, '9', 'ci', ?, ?, ?, ?)", PROJECT, H1, T0 + 2000, T0 + 3000, T0 + 3000)

    what_if, reviews = _what_if(snap)

    assert {comment: review["held"] for comment, review in reviews.items()} == {
        "approved": "approval", "answered": "answered", "ci": None}
    assert all(review["dispatch"][wait][bound] == T0 + 3000 for review in reviews.values()
               for wait in ("5m", "10m", "20m") for bound in ("lower", "upper"))
    assert what_if["sample"]["held"] == {"answered": 1, "approval": 1}


def test_what_if_reports_sample_coverage_and_bounds(snap):
    snap.verdict("r", handled=3000)
    snap.qa("qa", start=-100, finish=3000, result="PASS")
    snap.fix("f", "r", created=3000)
    snap.verdict("open", ticket="8")
    snap.qa("running", ticket="8")
    snap.verdict("waiting", ticket="9", handled=None)

    without_slots = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL)["what_if"]

    assert without_slots["sample"] == {"reviews": 3, "included": 1, "small": True, "held": {}, "results": 1,
                                       "excluded": {"unaccepted": 1, "unfinished-qa": 1}}
    bounds = without_slots["5m"]
    assert (bounds["lower"]["recovered_seconds"], bounds["upper"]["recovered_seconds"]) == (0, 2700)
    assert _what_if(snap)[0]["5m"]["lower"]["recovered_seconds"] == 2700


@pytest.mark.parametrize("unknown_reason", ["no-slots", "unplaced-worker", "timed-out-qa"])
def test_what_if_known_blocker_holds_both_bounds_when_capacity_or_qa_is_unknown(snap, unknown_reason):
    snap.verdict("r", handled=1200)
    snap.qa("q", start=-60, finish=900, result="PASS")
    snap.ci("ci", 0, 1200)
    snap.fix("f", "r", created=1200)
    slots = None
    if unknown_reason != "no-slots":
        slots = {"claude": 1}
    if unknown_reason == "unplaced-worker":
        snap.worker("w", -100, None, 1300)
    if unknown_reason == "timed-out-qa":
        snap.job("qa-job", "ready", -60, 900, action="qa", recipient="qa", timeout=300)

    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots=slots)

    assert result["partition"]["other_blocker"] == 900
    assert all(result["reviews"][0]["dispatch"][wait][bound] == T0 + 1200
               for wait in ("5m", "10m", "20m") for bound in ("lower", "upper"))


def _placed_fix(snap, created, placed, finished):
    snap.fix("f", "r", created=created, finished=finished)
    snap._write("CREATE TABLE IF NOT EXISTS account_placements"
                " (job_id TEXT, account TEXT, harness TEXT, device TEXT, placed_at REAL)")
    snap._write("INSERT INTO account_placements VALUES ('f', 'account', 'claude', 'mac', ?)", T0 + placed)


@pytest.mark.parametrize(("next_head", "unchanged", "moved"), [
    (1300, (1, 0, 0), (1, 0, 0)),
    (700, (1, 0, 0), (1, 1, 0)),
    (None, (1, 0, 1), (1, 0, 1)),
])
def test_what_if_superseded_only_after_the_next_head_and_unknown_without_one(snap, next_head, unchanged, moved):
    snap.verdict("r")
    snap.qa("q", start=0, finish=650, result="PASS")
    snap.job("qa-job", "ready", 0, 650, action="qa", recipient="qa", timeout=600)
    _placed_fix(snap, 600, 1000, 1200)
    if next_head is not None:
        snap.qa("next", head=H2, start=next_head, finish=next_head + 100, result="PASS")

    what_if, reviews = _what_if(snap)

    assert reviews["r"]["dispatch"]["5m"]["lower"] == T0 + 300
    keys = ("late_results", "superseded_results", "supersession_unknown")
    assert tuple(what_if["unchanged"][key] for key in keys) == unchanged
    assert tuple(what_if["5m"]["lower"][key] for key in keys) == moved


@pytest.mark.parametrize(("slices", "measured"), [(1, 600), (2, 1200)])
def test_what_if_duplicated_cost_sums_recorded_lane_time(snap, slices, measured):
    snap.verdict("r")
    snap.qa("q", start=-60, finish=900, result="PASS")
    for slice in range(1, slices + 1):
        snap.lane("q", slice, -60, 900)
    snap.fix("f", "r", created=900)
    snap.verdict("bare", ticket="8")
    snap.qa("no-lanes", ticket="8", start=-60, finish=900, result="PASS")
    snap.fix("f8", "bare", created=900, ticket="8")

    what_if, _ = _what_if(snap)

    assert what_if["5m"]["lower"]["duplicated_lane_seconds"] == measured
    assert what_if["5m"]["lower"]["estimated_duplicated_run_seconds"] == 600
    assert what_if["unchanged"]["duplicated_lane_seconds"] == 0


@pytest.mark.parametrize("unplaced", [(-95, 1200), (850, 1200)])
def test_what_if_known_slot_exhaustion_outranks_an_unplaced_worker(snap, unplaced):
    snap.verdict("r", handled=1200)
    snap.qa("q", start=-60, finish=900, result="PASS")
    snap.fix("f", "r", created=1200)
    snap.worker("busy", -100, -90, 1200)
    snap.worker("unplaced", unplaced[0], None, unplaced[1])

    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": 1})

    assert result["partition"]["no_capacity"] == 900
    assert all(result["reviews"][0]["dispatch"][wait][bound] == T0 + 1200
               for wait in ("5m", "10m", "20m") for bound in ("lower", "upper"))


def test_controls_pass_with_known_answers():
    controls = eval_qa_fix_wait.controls()

    assert {name: control["passed"] for name, control in controls.items()} == {
        "no-slot": True, "simultaneous": True, "late-defect": True, "clean-retry": True}
    assert controls["no-slot"]["observed"]["partition"]["no_capacity"] == 1200
    assert controls["late-defect"]["observed"]["delayed_findings"] == {
        "unchanged": 0, "5m": 1, "10m": 1, "20m": 0}


def test_controls_match_the_snapshot_pipeline(snap):
    snap.verdict("no-slot", handled=0)
    snap.qa("busy-qa", start=-100, finish=1200, result="PASS")
    snap.fix("f1", "no-slot", created=1200)
    snap.worker("busy", -100, -100, 1200)
    snap.verdict("simultaneous", ticket="8", handled=0)
    snap.qa("same-second", ticket="8", start=-100, finish=0, result="PASS")
    snap.fix("f8", "simultaneous", created=0, ticket="8")
    snap.verdict("retry", ticket="9", handled=0)
    snap.qa("retried", ticket="9", start=-100, finish=900, result="PASS", lanes=(1, 2))
    snap.fix("f9", "retry", created=900, ticket="9")

    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": 1})
    reviews = {review["comment_id"]: review for review in result["reviews"]}
    controls = result["controls"]

    assert reviews["no-slot"]["partition"] == controls["no-slot"]["observed"]["partition"]
    assert reviews["simultaneous"]["partition"] == controls["simultaneous"]["observed"]["partition"]
    assert all(reviews[comment]["dispatch"][wait]["lower"] == reviews[comment]["dispatch"]["unchanged"]
               for comment in ("no-slot", "simultaneous") for wait in ("5m", "10m", "20m"))
    assert (result["counts"]["lane_retries"], result["counts"]["qa_restarts"]) == (1, 0)
    assert result["what_if"]["5m"]["lower"]["delayed_findings"] == 0


def _report(included=5, recovered=(600, 300, 0), upper=None, findings=(0, 0, 0), base=0, results=None, **statuses):
    upper = upper or recovered

    def scenario(seconds, delayed):
        return {"recovered_seconds": seconds, "delayed_findings": delayed}

    what_if = {"sample": {"results": included if results is None else results},
               "unchanged": scenario(0, base), **{
        f"{wait}m": {"lower": scenario(low, delayed), "upper": scenario(high, delayed)}
        for wait, low, high, delayed in zip((5, 10, 20), recovered, upper, findings)}}
    return dict.fromkeys(eval_qa_fix_wait.STATUSES, 0) | {"joined": included, **statuses}, what_if


PASSED = {name: {"passed": True} for name in ("no-slot", "simultaneous", "late-defect", "clean-retry")}


def test_recommend_warranted_at_the_shortest_wait_without_delayed_findings():
    statuses, what_if = _report(findings=(1, 0, 0))
    assert eval_qa_fix_wait.recommend(statuses, what_if, PASSED, []) == {
        "decision": "warranted", "reasons": [], "wait_minutes": 10, "reviews": 5,
        "recovered_minutes_per_review": {"lower": 1.0, "upper": 1.0}}
    statuses, what_if = _report(recovered=(600, 300, 60), findings=(2, 1, 0), base=1)
    assert eval_qa_fix_wait.recommend(statuses, what_if, PASSED, [])["wait_minutes"] == 20


@pytest.mark.parametrize(("report", "reasons"), [
    (_report(recovered=(0, 0, 0)), ["no-qa-only-time"]),
    (_report(findings=(1, 1, 1)), ["delayed-findings"]),
    (_report(findings=(1, 1, 1), base=1), ["delayed-findings"]),
])
def test_recommend_not_warranted(report, reasons):
    assert eval_qa_fix_wait.recommend(*report, PASSED, []) == {"decision": "not-warranted", "reasons": reasons}


@pytest.mark.parametrize(("report", "controls", "missing", "reasons"), [
    (_report(), PASSED | {"simultaneous": {"passed": False}}, [], ["control-failed:simultaneous"]),
    (_report(), PASSED, ["claude"], ["missing-slots:claude"]),
    (_report(included=4), PASSED, [], ["sample:4<5"]),
    (_report(included=8, **{"unfinished-qa": 2, "later-head": 1}), PASSED, [], ["coverage:8/11"]),
    (_report(recovered=(0, 0, 0), upper=(60, 0, 0)), PASSED, [], ["unknown-time"]),
    (_report(results=0), PASSED, [], ["sample:0<5", "coverage:0/5", "no-result:5"]),
    (_report(included=6, results=4), PASSED, [], ["sample:4<5", "coverage:4/6", "no-result:2"]),
])
def test_recommend_withholds_when_evidence_is_missing(report, controls, missing, reasons):
    assert eval_qa_fix_wait.recommend(*report, controls, missing) == {"decision": "withheld", "reasons": reasons}


def test_collect_withholds_without_slots_for_the_fix_recipient(snap):
    for ticket in "12345":
        snap.verdict(f"r{ticket}", ticket=ticket, handled=900)
        snap.qa(f"q{ticket}", ticket=ticket, start=-100, finish=900, result="PASS")
        snap.fix(f"f{ticket}", f"r{ticket}", created=900, ticket=ticket)

    assert eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL)["recommendation"] == {
        "decision": "withheld", "reasons": ["missing-slots:claude"]}
    assert eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": 1})["recommendation"] == {
        "decision": "warranted", "reasons": [], "wait_minutes": 5, "reviews": 5,
        "recovered_minutes_per_review": {"lower": 10.0, "upper": 10.0}}


def _five_reviews(snap, *, result=None, state="cancelled", finish=900, timeout=None):
    for n, ticket in enumerate("12345"):
        at = n * 3600
        snap.verdict(f"r{ticket}", ticket=ticket, at=at, handled=at + 900)
        snap.qa(f"q{ticket}", ticket=ticket, start=at, finish=at + finish, result=result, state=state,
                job=f"qa{ticket}")
        if timeout is not None:
            snap.job(f"qa{ticket}", "", at, at + finish, action="qa", recipient="codex", ticket=ticket,
                     timeout=timeout)
        snap.fix(f"f{ticket}", f"r{ticket}", created=at + 900, finished=at + 930, ticket=ticket)


@pytest.mark.parametrize(("result", "state"), [(None, "cancelled"), ("BLOCKED", "reported")])
def test_collect_withholds_when_no_review_has_a_qa_outcome(snap, result, state):
    _five_reviews(snap, result=result, state=state)

    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": 1})

    assert result["what_if"]["sample"]["results"] == 0
    assert result["recommendation"] == {
        "decision": "withheld", "reasons": ["sample:0<5", "coverage:0/5", "no-result:5"]}


def test_collect_never_recommends_a_wait_with_delayed_findings(snap):
    _five_reviews(snap, result="FAIL", state="reported", finish=960, timeout=900)

    result = eval_qa_fix_wait.collect(snap.path, PROJECT, SINCE, UNTIL, slots={"claude": 1})

    assert result["what_if"]["unchanged"]["delayed_findings"] == 5
    assert result["what_if"]["5m"]["upper"]["delayed_findings"] == 5
    assert result["recommendation"] == {"decision": "not-warranted", "reasons": ["delayed-findings"]}


def test_cli_reports_controls_and_recommendation(snap, tmp_path):
    snap.verdict("r", handled=900)
    snap.qa("q", start=-100, finish=900, result="PASS")
    snap.fix("f", "r", created=900)
    command = [sys.executable, str(SCRIPT), "--db", str(snap.path), "--project", PROJECT,
               "--since", SINCE, "--until", UNTIL, "--slots", "claude=1", "--slots", "codex=2"]

    result = json.loads(subprocess.run(command, capture_output=True, check=True).stdout)

    assert result["recommendation"] == {"decision": "withheld", "reasons": ["sample:1<5"]}
    assert all(control["passed"] for control in result["controls"].values())
    out = tmp_path / "report.json"
    subprocess.run([*command, "--out", str(out)], check=True)
    assert json.loads(out.read_text()) == result
    controls = subprocess.run([sys.executable, str(SCRIPT), "--controls"], capture_output=True, check=True)
    assert json.loads(controls.stdout) == result["controls"]


@pytest.mark.parametrize("extra", [["--slots", "claude"], ["--slots", "claude=-1"], ["--out", "SNAPSHOT"]])
def test_cli_refuses_bad_slots_and_overwriting_the_snapshot(snap, extra):
    snap.verdict("r")
    extra = [str(snap.path) if arg == "SNAPSHOT" else arg for arg in extra]
    refused = subprocess.run([sys.executable, str(SCRIPT), "--db", str(snap.path), "--project", PROJECT,
                              "--since", SINCE, "--until", UNTIL, *extra], capture_output=True, text=True)
    assert refused.returncode == 2
    assert refused.stdout == ""


@pytest.mark.parametrize("extra", [["--db", "SNAPSHOT", "--out", "SNAPSHOT"], ["--db", "SNAPSHOT"],
                                   ["--project", PROJECT], ["--slots", "claude=1"]])
def test_cli_controls_refuse_snapshot_arguments(snap, extra):
    snap.verdict("r")
    before = snap.path.read_bytes()
    extra = [str(snap.path) if arg == "SNAPSHOT" else arg for arg in extra]
    refused = subprocess.run([sys.executable, str(SCRIPT), "--controls", *extra], capture_output=True, text=True)
    assert refused.returncode == 2
    assert refused.stdout == ""
    assert snap.path.read_bytes() == before


def test_cli_requires_a_snapshot_unless_running_controls():
    refused = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
    assert refused.returncode == 2
    assert "--db" in refused.stderr
