import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import eval_qa_fix_wait
from lib.dispatch.schema import StateSchema
from lib.queue import SQLiteJobQueue

PROJECT = "acme/widgets"
H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
T0 = 1_796_000_000.0
SINCE, UNTIL = "2026-11-30T00:00:00Z", "2026-12-31T00:00:00Z"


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
           repo=PROJECT, lanes=(), state=None):
        state = state or ("running" if finish is None else "reported")
        self._write("INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, attempt, scope, runner, arm, job_id, state,"
                    " result, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, 'full', 'codex', 'primary', 'qa-job', ?, ?, ?, ?)",
                    run_id, repo, ticket, head, round, attempt, state, result, T0 + start,
                    None if finish is None else T0 + finish)
        for lane_attempt in lanes:
            self._write("INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha,"
                        " base_commit, runner, state, attempt, started_at) VALUES"
                        " (?, ?, 'qa-job', 1, 'head', 1, '[]', ?, 'base', 'codex', 'reported', ?, ?)",
                        f"{run_id}-{lane_attempt}", run_id, head, lane_attempt, T0 + start)

    def fix(self, job_id, comment, *, created, finished=None, attempt=1, head=H1, ticket="7", requeues=(),
            event="requeued"):
        self._write("INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,"
                    " timeout_seconds, generation, attempt, head, state, created_at, last_activity_at, finished_at)"
                    " VALUES (?, ?, ?, ?, 'fix', 'claude', ?, 3600, 1, ?, ?, ?, ?, ?, ?)",
                    job_id, job_id, PROJECT, ticket, comment, attempt, head,
                    "running" if finished is None else "done", T0 + created, T0 + created,
                    None if finished is None else T0 + finished)
        for at in requeues:
            self._write("INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail,"
                        " recorded_at) VALUES (?, ?, ?, 'fix', 'claude', ?, '', ?)",
                        job_id, PROJECT, ticket, event, T0 + at)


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
