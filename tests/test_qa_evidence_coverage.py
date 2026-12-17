from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import socket
import sqlite3
import subprocess
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.qa_support import (
    HEAD_A,
    HEAD_B,
    REPO,
    TICKET,
    Harness,
    approve_evidence_check,
    evidence_verdict,
    qa_config,
    qa_report,
    ready,
    scenarios,
    verdict,
)

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "qa_evidence_coverage.py"
OTHER_REPO = "maxharris1/other-project"

BASE_SINCE = datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)
BASE_UNTIL = datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)
LO = BASE_SINCE.timestamp()
HI = BASE_UNTIL.timestamp()


def _load_module():
    assert SCRIPT.is_file(), f"missing script: {SCRIPT}"
    spec = importlib.util.spec_from_file_location("qa_evidence_coverage", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _iso(epoch: float) -> str:
    return _utc(epoch).isoformat().replace("+00:00", "Z")


def _blocking_retry_fixture(tmp_path: Path, *, with_evidence_link: bool) -> Harness:
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    run.finish("qa", "q1")
    run.poll(4)
    body = (
        "Evidence: https://evidence.example/run/q2\n"
        "| qa-1 | ac-1 | Verified | https://evidence.example/run/q2 |\n"
        if with_evidence_link
        else "| qa-1 | ac-1 | Verified | local |\n"
    )
    run.post("q2", qa_report(HEAD_A, "PASS", body=body))
    run.finish("qa", "q2")
    run.poll(3)
    return run


def _evidence_jobs(run: Harness) -> list[tuple]:
    return run.rows(
        "SELECT head, state FROM jobs WHERE action = 'review' "
        "AND json_extract(detail, '$.source') = 'qa-evidence' ORDER BY rowid"
    )


def _snapshot_hashes(directory: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            result[str(path.relative_to(directory))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class SyntheticSnapshot:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.executescript(
            """
            CREATE TABLE qa_runs (
                run_id TEXT PRIMARY KEY,
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                head TEXT NOT NULL,
                patch_id TEXT,
                round INTEGER NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 1,
                scope TEXT NOT NULL,
                runner TEXT NOT NULL,
                arm TEXT NOT NULL,
                job_id TEXT,
                state TEXT NOT NULL,
                result TEXT,
                cause TEXT,
                reason TEXT,
                comment_id TEXT,
                started_at REAL NOT NULL,
                finished_at REAL
            );
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                dedupe_key TEXT NOT NULL UNIQUE,
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                action TEXT NOT NULL,
                recipient TEXT NOT NULL,
                source_comment_id TEXT NOT NULL,
                timeout_seconds INTEGER NOT NULL DEFAULT 600,
                generation INTEGER NOT NULL DEFAULT 1,
                attempt INTEGER NOT NULL DEFAULT 1,
                head TEXT,
                detail TEXT,
                state TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_activity_at REAL NOT NULL,
                finished_at REAL,
                handoff_comment_id TEXT,
                failure_handled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE qa_evidence_approvals (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                report_id TEXT NOT NULL,
                PRIMARY KEY (repo, ticket_id, comment_id)
            );
            CREATE TABLE handled_comments (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                outcome TEXT NOT NULL,
                PRIMARY KEY (repo, ticket_id, comment_id)
            );
            CREATE TABLE handled_times (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                handled_at REAL NOT NULL,
                PRIMARY KEY (repo, ticket_id, comment_id)
            );
            CREATE TABLE ticket_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                at REAL NOT NULL,
                source TEXT NOT NULL
            );
            """
        )
        self.seq = 0

    def _next(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}-{self.seq:04d}-secret99"

    def transition(
        self,
        ticket_id: str,
        to_state: str,
        at: float,
        *,
        repo: str = REPO,
        from_state: str | None = "review",
        source: str = "set-state",
    ) -> None:
        self.conn.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (repo.lower(), ticket_id, from_state, to_state, at, source),
        )

    def qa_run(
        self,
        ticket_id: str,
        head: str,
        *,
        repo: str = REPO,
        result: str | None = "PASS",
        state: str = "reported",
        arm: str = "primary",
        scope: str = "full",
        reason: str | None = None,
        comment_id: str | None = None,
        started_at: float = LO + 10,
        finished_at: float | None = LO + 60,
        attempt: int = 1,
        runner: str = "claude-cloud",
    ) -> tuple[str, str | None]:
        run_id = self._next("run")
        job_id = None if scope == "none" else self._next("qajob")
        if comment_id is None and scope != "none" and result is not None:
            comment_id = self._next("qacmt")
        self.conn.execute(
            "INSERT INTO qa_runs VALUES (?, ?, ?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
            (
                run_id,
                repo.lower(),
                ticket_id,
                head,
                attempt,
                scope,
                runner,
                arm,
                job_id,
                state,
                result,
                reason,
                comment_id,
                started_at,
                finished_at,
            ),
        )
        return run_id, comment_id

    def evidence_job(
        self,
        ticket_id: str,
        head: str | None,
        report_id: str | None,
        *,
        repo: str = REPO,
        state: str = "queued",
        created_at: float = LO + 70,
        finished_at: float | None = None,
        handoff_comment_id: str | None = None,
        dedupe_key: str | None = None,
        raw_detail: str | None = None,
        source: str | None = "qa-evidence",
    ) -> str:
        job_id = self._next("evjob")
        if dedupe_key is None:
            suffix = f"qa-{report_id}" if report_id else self._next("dk")
            dedupe_key = f"review:{repo.lower()}\x1f{ticket_id}:{head or 'missing'}:r1:{suffix}:{self.seq}"
        if raw_detail is None:
            payload: dict[str, object] = {"round": "1/3"}
            if source is not None:
                payload["source"] = source
            if report_id is not None:
                payload["evidence"] = {
                    "qa": {
                        "report_id": report_id,
                        "result": "PASS",
                        "report_url": f"https://github.com/{repo}/pull/1#issuecomment-{report_id}",
                        "evidence_url": f"https://evidence.example/run/{report_id}",
                    }
                }
            detail = json.dumps(payload, sort_keys=True)
        else:
            detail = raw_detail
        self.conn.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, 'review', 'codex', 'v1', 600, 1, 1, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                job_id,
                dedupe_key,
                repo,
                ticket_id,
                head,
                detail,
                state,
                created_at,
                finished_at or created_at,
                finished_at,
                handoff_comment_id,
            ),
        )
        return job_id

    def handle_comment(
        self,
        ticket_id: str,
        comment_id: str,
        outcome: str,
        handled_at: float | None,
        *,
        repo: str = REPO,
    ) -> None:
        self.conn.execute(
            "INSERT INTO handled_comments VALUES (?, ?, ?, ?)",
            (repo.lower(), ticket_id, comment_id, outcome),
        )
        if handled_at is not None:
            self.conn.execute(
                "INSERT INTO handled_times VALUES (?, ?, ?, ?)",
                (repo.lower(), ticket_id, comment_id, handled_at),
            )

    def approval(
        self,
        ticket_id: str,
        comment_id: str,
        job_id: str,
        report_id: str,
        *,
        repo: str = REPO,
        handled_at: float | None = LO + 120,
        outcome: str | None = "evidence-check-approved",
    ) -> None:
        self.conn.execute(
            "INSERT INTO qa_evidence_approvals VALUES (?, ?, ?, ?, ?)",
            (repo.lower(), ticket_id, comment_id, job_id, report_id),
        )
        if outcome is not None:
            self.handle_comment(ticket_id, comment_id, outcome, handled_at, repo=repo)

    def close(self) -> Path:
        self.conn.commit()
        self.conn.close()
        return self.path


def test_fixture_without_evidence_link_hands_off_directly_with_zero_evidence_approvals(
    tmp_path: Path,
) -> None:
    coverage = _load_module()
    run = _blocking_retry_fixture(tmp_path, with_evidence_link=False)

    assert run.actions.handoffs == [HEAD_A]
    assert _evidence_jobs(run) == []

    report = coverage.build_report(
        run.queue.path,
        repo=REPO,
        since=_utc(900.0),
        until=_utc(run.now[0] + 60.0),
    )

    assert report["status"] == "ok"
    assert report["primary_reports"]["PASS"] == {
        "in_window": 1,
        "approved": 0,
        "pending_check": 0,
        "other_outcome": 0,
        "no_observed_check": {"total": 1, "terminal_absence": 1, "unresolved": 0},
        "unknown": 0,
        "superseded": 0,
        "other_outcomes": {
            "revised": 0,
            "blocked": 0,
            "rejected": 0,
            "job_failed": 0,
            "job_cancelled": 0,
            "other": 0,
        },
    }
    assert report["primary_reports"]["PARTIAL"]["in_window"] == 0
    assert report["totals"]["in_window"] == 1
    assert report["totals"]["approved"] == 0
    assert report["rates"]["PASS"]["approved_over_in_window"] == 0.0
    assert report["rates"]["PASS"]["approved_over_resolved"] == 0.0
    assert report["unknowns"]["total"] == 0
    assert report["caveats"]["absence_cause"] == "not_inferred_from_silence"
    assert report["caveats"]["link_accessibility"] == "not_verified"
    assert report["caveats"]["approval_correctness"] == "not_verified"


def test_fixture_with_evidence_link_queues_pending_evidence_check_and_cutoff_blocks_later_approval(
    tmp_path: Path,
) -> None:
    coverage = _load_module()
    run = _blocking_retry_fixture(tmp_path, with_evidence_link=True)

    assert run.actions.handoffs == []
    assert _evidence_jobs(run) == [(HEAD_A, "queued")]
    queued_cutoff = run.now[0]

    before_approval = coverage.build_report(
        run.queue.path,
        repo=REPO,
        since=_utc(900.0),
        until=_utc(queued_cutoff),
    )
    assert before_approval["primary_reports"]["PASS"]["in_window"] == 1
    assert before_approval["primary_reports"]["PASS"]["pending_check"] == 1
    assert before_approval["primary_reports"]["PASS"]["approved"] == 0
    assert before_approval["primary_reports"]["PASS"]["no_observed_check"]["total"] == 0

    run.now[0] += 120.0
    approve_evidence_check(run, "e1")
    run.poll()
    assert run.actions.handoffs == [HEAD_A]
    after_cutoff = run.now[0] + 60.0

    rewound = coverage.build_report(
        run.queue.path,
        repo=REPO,
        since=_utc(900.0),
        until=_utc(queued_cutoff),
    )
    assert rewound["primary_reports"]["PASS"]["in_window"] == 1
    assert rewound["primary_reports"]["PASS"]["pending_check"] == 1
    assert rewound["primary_reports"]["PASS"]["approved"] == 0

    approved = coverage.build_report(
        run.queue.path,
        repo=REPO,
        since=_utc(900.0),
        until=_utc(after_cutoff),
    )
    assert approved["primary_reports"]["PASS"]["in_window"] == 1
    assert approved["primary_reports"]["PASS"]["approved"] == 1
    assert approved["primary_reports"]["PASS"]["pending_check"] == 0
    assert approved["rates"]["PASS"]["approved_over_in_window"] == 1.0
    assert approved["rates"]["PASS"]["approved_over_resolved"] == 1.0

    later_window = coverage.build_report(
        run.queue.path,
        repo=REPO,
        since=_utc(queued_cutoff),
        until=_utc(after_cutoff),
    )
    assert later_window["primary_reports"]["PASS"]["in_window"] == 0
    assert later_window["observations"]["outside_window_passes"]["before_window"] == 1


def _assert_timing_conflict(report: dict, result: str) -> None:
    _assert_invariants(report)
    row = report["primary_reports"][result]
    assert row["in_window"] == 1
    assert row["approved"] == 0
    assert row["pending_check"] == 0
    assert row["unknown"] == 1
    assert report["unknowns"]["reasons"]["incomplete_timing"] == 1
    assert report["rates"]["total"] == {"approved_over_in_window": 0.0, "approved_over_resolved": None}


@pytest.mark.parametrize("result", ["PASS", "PARTIAL"])
@pytest.mark.parametrize("state", ["done", "queued", "running"])
def test_check_created_before_report_is_unknown(tmp_path: Path, result: str, state: str) -> None:
    coverage = _load_module()
    snap = SyntheticSnapshot(tmp_path / "early.db")
    _, report_id = snap.qa_run(TICKET, HEAD_A, result=result, finished_at=LO + 50)
    assert report_id is not None
    if state == "done":
        job = snap.evidence_job(
            TICKET, HEAD_A, report_id, state=state, created_at=LO + 30, finished_at=LO + 35,
            handoff_comment_id="early",
        )
        snap.approval(TICKET, "early", job, report_id, handled_at=LO + 40)
    else:
        snap.evidence_job(TICKET, HEAD_A, report_id, state=state, created_at=LO + 30)

    report = coverage.build_report(snap.close(), repo=REPO, since=BASE_SINCE, until=_utc(LO + 81))
    _assert_timing_conflict(report, result)


def test_only_valid_duplicate_can_prove_coverage_from_report_tick(tmp_path: Path) -> None:
    coverage = _load_module()
    snap = SyntheticSnapshot(tmp_path / "duplicates.db")
    _, report_id = snap.qa_run(TICKET, HEAD_A, finished_at=LO + 50)
    assert report_id is not None
    for comment, created, handled in [("early", 49, 60), ("same-tick", 50, 80)]:
        job = snap.evidence_job(
            TICKET, HEAD_A, report_id, state="done", created_at=LO + created, finished_at=LO + handled,
            handoff_comment_id=comment,
        )
        snap.approval(TICKET, comment, job, report_id, handled_at=LO + handled)
    path = snap.close()

    at_cutoff = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 80))
    _assert_timing_conflict(at_cutoff, "PASS")
    approved = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 81))
    _assert_invariants(approved)
    assert approved["observations"]["duplicate_evidence_jobs"] == 1
    assert approved["totals"]["in_window"] == approved["totals"]["approved"] == 1
    assert approved["unknowns"]["total"] == 0


def test_blocking_retry_approval_cannot_predate_its_report(tmp_path: Path) -> None:
    coverage = _load_module()
    run = _blocking_retry_fixture(tmp_path, with_evidence_link=True)
    run.now[0] += 120
    approve_evidence_check(run, "e1")
    run.poll()
    [(start, reported, created, handled)] = run.rows(
        "SELECT r.started_at, r.finished_at, j.created_at, t.handled_at "
        "FROM qa_evidence_approvals a JOIN qa_runs r ON r.comment_id = a.report_id "
        "JOIN jobs j ON j.id = a.job_id JOIN handled_times t ON t.comment_id = a.comment_id"
    )
    assert (reported - start, created - start, handled - start) == (90, 120, 300)
    since, until = _utc(start), _utc(start + 360)
    pending = coverage.build_report(run.queue.path, repo=REPO, since=since, until=_utc(handled))
    assert pending["totals"]["pending_check"] == 1
    assert pending["totals"]["approved"] == 0
    approved = coverage.build_report(run.queue.path, repo=REPO, since=since, until=until)
    assert approved["totals"]["in_window"] == approved["totals"]["approved"] == 1

    copy = tmp_path / "late-report.db"
    with run.queue.connect() as source, sqlite3.connect(copy) as target:
        source.backup(target)
        target.execute("UPDATE qa_runs SET finished_at = ? WHERE comment_id = 'q2'", (start + 359.99,))
    _assert_timing_conflict(coverage.build_report(copy, repo=REPO, since=since, until=until), "PASS")


def test_evidence_check_rejections_revise_blocked_and_unmarked_verdict_replay(
    tmp_path: Path,
) -> None:
    coverage = _load_module()

    revise_run = _blocking_retry_fixture(tmp_path / "revise", with_evidence_link=True)
    job = revise_run.queue.claim("codex")
    assert job is not None
    revise_run.post(
        "e-rev",
        evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body="- [blocking] f-1 missing receipt\n"),
    )
    revise_run.queue.finish(job.id, owner="codex", handoff_comment_id="e-rev")
    revise_run.poll()
    revise_report = coverage.build_report(
        revise_run.queue.path, repo=REPO, since=_utc(900.0), until=_utc(revise_run.now[0] + 60.0)
    )
    assert revise_report["primary_reports"]["PASS"]["in_window"] == 1
    assert revise_report["primary_reports"]["PASS"]["approved"] == 0
    assert revise_report["primary_reports"]["PASS"]["other_outcome"] == 1
    assert revise_report["primary_reports"]["PASS"]["other_outcomes"]["revised"] == 1

    blocked_run = _blocking_retry_fixture(tmp_path / "blocked", with_evidence_link=True)
    job = blocked_run.queue.claim("codex")
    assert job is not None
    blocked_run.post(
        "e-blk",
        evidence_verdict(HEAD_A, "1/3", verdict_="BLOCKED", body="- [blocking] f-1 broken link\n"),
    )
    blocked_run.queue.finish(job.id, owner="codex", handoff_comment_id="e-blk")
    blocked_run.poll()
    blocked_report = coverage.build_report(
        blocked_run.queue.path, repo=REPO, since=_utc(900.0), until=_utc(blocked_run.now[0] + 60.0)
    )
    assert blocked_report["primary_reports"]["PASS"]["other_outcome"] == 1
    assert blocked_report["primary_reports"]["PASS"]["other_outcomes"]["blocked"] == 1

    rejected_run = _blocking_retry_fixture(tmp_path / "rejected", with_evidence_link=True)
    job = rejected_run.queue.claim("codex")
    assert job is not None
    rejected_run.post("e-unmarked", verdict(HEAD_A, "APPROVE"))
    rejected_run.queue.finish(job.id, owner="codex", handoff_comment_id="e-unmarked")
    rejected_run.poll()
    first_reject_report = coverage.build_report(
        rejected_run.queue.path, repo=REPO, since=_utc(900.0), until=_utc(rejected_run.now[0] + 60.0)
    )
    assert first_reject_report["primary_reports"]["PASS"]["approved"] == 0
    assert first_reject_report["primary_reports"]["PASS"]["pending_check"] == 1
    assert first_reject_report["observations"]["duplicate_evidence_jobs"] == 1

    retry_job = rejected_run.queue.claim("codex")
    assert retry_job is not None
    rejected_run.post("e-unmarked-2", verdict(HEAD_A, "APPROVE"))
    rejected_run.queue.finish(retry_job.id, owner="codex", handoff_comment_id="e-unmarked-2")
    rejected_run.poll()
    rejected_report = coverage.build_report(
        rejected_run.queue.path, repo=REPO, since=_utc(900.0), until=_utc(rejected_run.now[0] + 60.0)
    )
    assert rejected_report["primary_reports"]["PASS"]["approved"] == 0
    assert rejected_report["primary_reports"]["PASS"]["other_outcome"] == 1
    assert rejected_report["primary_reports"]["PASS"]["other_outcomes"]["rejected"] == 1


def test_partial_vs_pass_duplicate_job_superseded_retry_and_cross_project_binding(
    tmp_path: Path,
) -> None:
    coverage = _load_module()
    snap = SyntheticSnapshot(tmp_path / "snap.db")

    snap.transition("pass-dup-approved", "review", LO + 5, from_state=None)
    _, rep_dup = snap.qa_run("pass-dup-approved", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 50)
    assert rep_dup is not None
    snap.evidence_job("pass-dup-approved", HEAD_A, rep_dup, state="cancelled", created_at=LO + 55, finished_at=LO + 60)
    j1 = snap.evidence_job(
        "pass-dup-approved", HEAD_A, rep_dup, state="done", created_at=LO + 65, finished_at=LO + 80,
        handoff_comment_id="ev-101a",
    )
    j2 = snap.evidence_job(
        "pass-dup-approved", HEAD_A, rep_dup, state="done", created_at=LO + 70, finished_at=LO + 90,
        handoff_comment_id="ev-101b",
    )
    snap.approval("pass-dup-approved", "ev-101a", j1, rep_dup, handled_at=LO + 85)
    snap.approval("pass-dup-approved", "ev-101b", j2, rep_dup, handled_at=LO + 95)

    snap.transition("partial-pending", "review", LO + 5, from_state=None)
    _, rep_partial = snap.qa_run("partial-pending", HEAD_A, result="PARTIAL", started_at=LO + 10, finished_at=LO + 50)
    assert rep_partial is not None
    snap.evidence_job("partial-pending", HEAD_A, rep_partial, state="running", created_at=LO + 60)

    snap.transition("pass-rerun", "review", LO + 5, from_state=None)
    _, rep_rerun_old = snap.qa_run(
        "pass-rerun",
        HEAD_A,
        result="PASS",
        state="cancelled",
        reason="rerun-qa",
        started_at=LO + 10,
        finished_at=LO + 40,
        attempt=1,
    )
    assert rep_rerun_old is not None
    j_old = snap.evidence_job(
        "pass-rerun",
        HEAD_A,
        rep_rerun_old,
        state="done",
        created_at=LO + 45,
        finished_at=LO + 55,
        handoff_comment_id="ev-103-old",
    )
    snap.approval("pass-rerun", "ev-103-old", j_old, rep_rerun_old, handled_at=LO + 60)
    _, rep_rerun_new = snap.qa_run(
        "pass-rerun",
        HEAD_A,
        result="PASS",
        state="reported",
        started_at=LO + 100,
        finished_at=LO + 140,
        attempt=2,
    )
    assert rep_rerun_new is not None
    snap.transition("pass-rerun", "handed-off", LO + 145)

    snap.transition("partial-stale", "review", LO + 5, from_state=None)
    snap.qa_run("partial-stale", HEAD_A, result="PARTIAL", state="stale", started_at=LO + 10, finished_at=LO + 50)

    snap.transition("pass-unresolved", "review", LO + 5, from_state=None)
    _, rep_unresolved = snap.qa_run("pass-unresolved", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 50)
    assert rep_unresolved is not None
    j_other_proj = snap.evidence_job(
        "pass-unresolved", HEAD_A, rep_unresolved, repo=OTHER_REPO, state="done", created_at=LO + 55,
        finished_at=LO + 65, handoff_comment_id="ev-other-proj",
    )
    snap.approval("pass-unresolved", "ev-other-proj", j_other_proj, rep_unresolved, repo=OTHER_REPO, handled_at=LO + 70)
    j_wrong_head = snap.evidence_job(
        "pass-unresolved", HEAD_B, rep_unresolved, state="done", created_at=LO + 55, finished_at=LO + 65,
        handoff_comment_id="ev-wrong-head",
    )
    snap.approval("pass-unresolved", "ev-wrong-head", j_wrong_head, rep_unresolved, handled_at=LO + 70)
    j_wrong_ticket = snap.evidence_job(
        "wrong-ticket", HEAD_A, rep_unresolved, state="done", created_at=LO + 55, finished_at=LO + 65,
        handoff_comment_id="ev-wrong-ticket",
    )
    snap.approval("wrong-ticket", "ev-wrong-ticket", j_wrong_ticket, rep_unresolved, handled_at=LO + 70)

    snap.transition("pass-unresolved", "review", LO + 5, repo=OTHER_REPO, from_state=None)
    snap.qa_run(
        "pass-unresolved", HEAD_A, repo=OTHER_REPO, result="PASS", started_at=LO + 10, finished_at=LO + 50,
        comment_id=rep_unresolved,
    )

    snap.qa_run("pass-dup-approved", HEAD_A, result="PASS", arm="shootout", started_at=LO + 10, finished_at=LO + 50)
    snap.qa_run(
        "pass-dup-approved", HEAD_B, result="PASS", scope="none", reason="carried:run-0001", comment_id=None,
        started_at=LO + 110, finished_at=LO + 110,
    )

    path = snap.close()

    before_rerun = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 98))
    _assert_invariants(before_rerun)
    assert before_rerun["primary_reports"]["PASS"]["in_window"] == 3
    assert before_rerun["primary_reports"]["PASS"]["approved"] == 2
    assert before_rerun["primary_reports"]["PASS"]["superseded"] == 0
    assert before_rerun["primary_reports"]["PASS"]["no_observed_check"] == {
        "total": 1,
        "terminal_absence": 0,
        "unresolved": 1,
    }

    full = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=BASE_UNTIL)
    _assert_invariants(full)
    assert full["primary_reports"]["PASS"] == {
        "in_window": 3,
        "approved": 1,
        "pending_check": 0,
        "other_outcome": 0,
        "no_observed_check": {"total": 2, "terminal_absence": 1, "unresolved": 1},
        "unknown": 0,
        "superseded": 1,
        "other_outcomes": {
            "revised": 0,
            "blocked": 0,
            "rejected": 0,
            "job_failed": 0,
            "job_cancelled": 0,
            "other": 0,
        },
    }
    assert full["primary_reports"]["PARTIAL"] == {
        "in_window": 1,
        "approved": 0,
        "pending_check": 1,
        "other_outcome": 0,
        "no_observed_check": {"total": 0, "terminal_absence": 0, "unresolved": 0},
        "unknown": 0,
        "superseded": 1,
        "other_outcomes": {
            "revised": 0,
            "blocked": 0,
            "rejected": 0,
            "job_failed": 0,
            "job_cancelled": 0,
            "other": 0,
        },
    }
    assert full["totals"]["in_window"] == 4
    assert full["totals"]["approved"] == 1
    assert full["totals"]["pending_check"] == 1
    assert full["totals"]["no_observed_check"] == {"total": 2, "terminal_absence": 1, "unresolved": 1}
    assert full["totals"]["superseded"] == 2
    assert full["observations"]["duplicate_evidence_jobs"] == 2
    assert full["observations"]["carried_no_run_passes_excluded"] == 1
    assert full["observations"]["non_primary_passes_excluded"] == 1
    assert full["rates"]["PASS"]["approved_over_in_window"] == round(1 / 3, 4)
    assert full["rates"]["PASS"]["approved_over_resolved"] == 0.5

    other = coverage.build_report(path, repo=OTHER_REPO, since=BASE_SINCE, until=BASE_UNTIL)
    _assert_invariants(other)
    assert other["primary_reports"]["PASS"]["in_window"] == 1
    assert other["primary_reports"]["PASS"]["approved"] == 1


def test_unresolved_vs_terminal_absence_across_report_gate_and_head_move(tmp_path: Path) -> None:
    coverage = _load_module()
    snap = SyntheticSnapshot(tmp_path / "gate_modes.db")

    snap.transition("report-gate-ticket", "handed-off", LO + 10, from_state="review", source="ship-state")
    snap.qa_run("report-gate-ticket", HEAD_A, result="PASS", started_at=LO + 20, finished_at=LO + 80)
    snap.transition("report-gate-ticket", "merged", LO + 300, from_state="handed-off", source="enter-merged")

    snap.transition("head-moved-ticket", "review", LO + 10, from_state=None)
    snap.qa_run("head-moved-ticket", HEAD_A, result="PASS", started_at=LO + 20, finished_at=LO + 80)
    snap.qa_run("head-moved-ticket", HEAD_B, result="FAIL", started_at=LO + 250, finished_at=LO + 280)

    path = snap.close()

    at_200 = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 200))
    _assert_invariants(at_200)
    assert at_200["primary_reports"]["PASS"]["no_observed_check"] == {
        "total": 2,
        "terminal_absence": 0,
        "unresolved": 2,
    }

    at_260 = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 260))
    _assert_invariants(at_260)
    assert at_260["primary_reports"]["PASS"]["no_observed_check"] == {
        "total": 2,
        "terminal_absence": 1,
        "unresolved": 1,
    }

    at_400 = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 400))
    _assert_invariants(at_400)
    assert at_400["primary_reports"]["PASS"]["no_observed_check"] == {
        "total": 2,
        "terminal_absence": 2,
        "unresolved": 0,
    }


def test_incomplete_identity_history_and_timing_surface_as_unknown(tmp_path: Path) -> None:
    coverage = _load_module()
    snap = SyntheticSnapshot(tmp_path / "unknowns.db")

    snap.transition("missing-comment", "review", LO + 5, from_state=None)
    snap.conn.execute(
        "INSERT INTO qa_runs VALUES ('run-301', ?, 'missing-comment', ?, NULL, 1, 1, 'full', 'claude-cloud',"
        " 'primary', 'qj-301', 'reported', 'PASS', NULL, NULL, NULL, ?, ?)",
        (REPO.lower(), HEAD_A, LO + 10, LO + 50),
    )

    snap.transition("short-head", "review", LO + 5, from_state=None)
    snap.qa_run("short-head", "abc1234", result="PASS", started_at=LO + 10, finished_at=LO + 50)

    snap.transition("missing-finish", "review", LO + 5, from_state=None)
    snap.qa_run("missing-finish", HEAD_A, result="PASS", started_at=LO + 10, finished_at=None)

    snap.transition("inverted-finish", "review", LO + 5, from_state=None)
    snap.qa_run("inverted-finish", HEAD_A, result="PASS", started_at=LO + 60, finished_at=LO + 50)

    snap.qa_run("no-transitions", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 50)

    snap.transition("missing-handled-time", "review", LO + 5, from_state=None)
    _, rep_no_time = snap.qa_run("missing-handled-time", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 50)
    assert rep_no_time is not None
    j_no_time = snap.evidence_job(
        "missing-handled-time", HEAD_A, rep_no_time, state="done", created_at=LO + 60, finished_at=LO + 80,
        handoff_comment_id="ev-306",
    )
    snap.approval("missing-handled-time", "ev-306", j_no_time, rep_no_time, handled_at=None)

    snap.transition("unbindable-job", "review", LO + 5, from_state=None)
    snap.qa_run("unbindable-job", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 50)
    snap.evidence_job(
        "unbindable-job", HEAD_A, None, state="queued", created_at=LO + 60,
        dedupe_key="t6-retry:job-prev:g2",
        raw_detail=json.dumps({"source": "qa-evidence", "round": "1/3"}),
    )

    snap.transition("rerun-no-replacement", "review", LO + 5, from_state=None)
    snap.qa_run(
        "rerun-no-replacement", HEAD_A, result="PASS", state="cancelled", reason="rerun-qa",
        started_at=LO + 10, finished_at=LO + 50,
    )

    snap.conn.execute(
        "INSERT INTO qa_evidence_approvals VALUES (?, 'orphan-approval', 'ev-orphan', 'job-missing', 'rep-missing')",
        (REPO.lower(),),
    )

    report = coverage.build_report(snap.close(), repo=REPO, since=BASE_SINCE, until=BASE_UNTIL)
    _assert_invariants(report)

    assert report["primary_reports"]["PASS"]["in_window"] == 6
    assert report["primary_reports"]["PASS"]["unknown"] == 6
    assert report["primary_reports"]["PASS"]["approved"] == 0
    assert report["unknowns"]["in_window_reports"] == 6
    assert report["unknowns"]["unplaced_reports"] == 2
    assert report["unknowns"]["unbound_records"] >= 1
    assert report["unknowns"]["reasons"]["incomplete_identity"] >= 3
    assert report["unknowns"]["reasons"]["incomplete_timing"] >= 4
    assert report["unknowns"]["reasons"]["incomplete_history"] >= 2


def test_missing_schema_tables_never_fabricate_zero_or_crash(tmp_path: Path) -> None:
    coverage = _load_module()
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()

    empty_report = coverage.build_report(empty, repo=REPO, since=BASE_SINCE, until=BASE_UNTIL)
    assert empty_report["status"] == "unavailable"
    assert empty_report["primary_reports"] == "unavailable"
    assert empty_report["unknowns"]["reasons"]["missing_schema"] >= 1

    partial = tmp_path / "partial.db"
    conn = sqlite3.connect(partial)
    conn.execute(
        """
        CREATE TABLE qa_runs (
            run_id TEXT PRIMARY KEY, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, head TEXT NOT NULL,
            scope TEXT NOT NULL, arm TEXT NOT NULL, state TEXT NOT NULL, result TEXT, reason TEXT,
            comment_id TEXT, started_at REAL NOT NULL, finished_at REAL
        )
        """
    )
    conn.execute(
        "INSERT INTO qa_runs VALUES ('r1', ?, '401', ?, 'full', 'primary', 'reported', 'PASS', NULL, 'c1', ?, ?)",
        (REPO.lower(), HEAD_A, LO + 10, LO + 50),
    )
    conn.commit()
    conn.close()

    partial_report = coverage.build_report(partial, repo=REPO, since=BASE_SINCE, until=BASE_UNTIL)
    assert partial_report["status"] == "ok"
    assert partial_report["primary_reports"]["PASS"]["in_window"] == 1
    assert partial_report["primary_reports"]["PASS"]["unknown"] == 1
    assert partial_report["unknowns"]["reasons"]["missing_schema"] >= 1


def test_single_file_copy_without_job_detail_sidecar_binds_standard_key_and_flags_retry_unknown(
    tmp_path: Path,
) -> None:
    coverage = _load_module()
    run = _blocking_retry_fixture(tmp_path / "full", with_evidence_link=True)

    single_dir = tmp_path / "single"
    single_dir.mkdir()
    single_db = single_dir / "snapshot.db"
    shutil.copyfile(run.queue.path, single_db)

    report = coverage.build_report(single_db, repo=REPO, since=_utc(900.0), until=_utc(run.now[0] + 60.0))
    _assert_invariants(report)
    assert report["primary_reports"]["PASS"]["in_window"] == 1
    assert report["primary_reports"]["PASS"]["pending_check"] == 1
    assert report["unknowns"]["total"] == 0

    conn = sqlite3.connect(single_db)
    conn.execute(
        "UPDATE jobs SET dedupe_key = 't6-retry:prior-job-1:g2' "
        "WHERE action = 'review' AND json_extract(detail, '$.source') = 'qa-evidence'"
    )
    conn.commit()
    conn.close()

    retry_report = coverage.build_report(single_db, repo=REPO, since=_utc(900.0), until=_utc(run.now[0] + 60.0))
    _assert_invariants(retry_report)
    assert retry_report["primary_reports"]["PASS"]["in_window"] == 1
    assert retry_report["primary_reports"]["PASS"]["unknown"] == 1
    assert retry_report["unknowns"]["reasons"]["incomplete_identity"] >= 1


@pytest.mark.parametrize("wal", [False, True])
@pytest.mark.parametrize("fmt", ["json", "text"])
def test_readonly_no_writes_no_network_and_strict_aggregate_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wal: bool,
    fmt: str,
) -> None:
    coverage = _load_module()
    run = _blocking_retry_fixture(tmp_path, with_evidence_link=True)
    approve_evidence_check(run, "e-secret-9876")
    run.poll()

    writer = None
    if wal:
        writer = sqlite3.connect(run.queue.path)
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("UPDATE qa_runs SET runner = 'claude-cloud' WHERE 1 = 1")
        writer.commit()
        assert Path(f"{run.queue.path}-wal").stat().st_size > 0

    before = _snapshot_hashes(tmp_path)

    def forbid(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network or subprocess call forbidden during offline coverage")

    monkeypatch.setattr(socket, "socket", forbid)
    monkeypatch.setattr(urllib.request, "urlopen", forbid)
    monkeypatch.setattr(subprocess, "Popen", forbid)

    try:
        code = coverage.main(
            [
                "--project",
                REPO,
                "--db",
                str(run.queue.path),
                "--since",
                _iso(900.0),
                "--until",
                _iso(run.now[0] + 60.0),
                "--format",
                fmt,
            ]
        )
    finally:
        after = _snapshot_hashes(tmp_path)
        if writer is not None:
            writer.close()

    assert code == 0
    assert after == before

    out = capsys.readouterr().out
    forbidden_substrings = [
        str(tmp_path),
        str(run.queue.path),
        run.queue.path.name,
        REPO,
        TICKET,
        HEAD_A,
        HEAD_A[:10],
        "q1",
        "q2",
        "e-secret-9876",
        "https://",
        "http://",
        "evidence.example",
        "claude-cloud",
        "codex",
        "Verified",
        "maxharris1",
    ]
    leaked = [item for item in forbidden_substrings if item in out]
    assert leaked == [], f"leaked forbidden values: {leaked}\n{out}"

    if fmt == "json":
        parsed = json.loads(out)
        assert parsed["primary_reports"]["PASS"]["approved"] == 1
        assert parsed["caveats"]["link_accessibility"] == "not_verified"
        assert parsed["caveats"]["approval_correctness"] == "not_verified"
        assert parsed["caveats"]["absence_cause"] == "not_inferred_from_silence"
    else:
        assert "QA evidence review coverage" in out
        assert "PASS:" in out
        assert "PARTIAL:" in out
        assert "not_inferred_from_silence" in out or "absence cause not inferred" in out.lower()


def _assert_invariants(report: dict) -> None:
    unk = report["unknowns"]
    assert sum(unk["reasons"].values()) == unk["total"]
    if report["status"] != "ok":
        return
    assert unk["total"] == unk["in_window_reports"] + unk["unplaced_reports"] + unk["unbound_records"]
    for kind in ("PASS", "PARTIAL"):
        row = report["primary_reports"][kind]
        no_chk = row["no_observed_check"]
        assert no_chk["total"] == no_chk["terminal_absence"] + no_chk["unresolved"]
        assert row["other_outcome"] == sum(row["other_outcomes"].values())
        assert row["in_window"] == (
            row["approved"] + row["pending_check"] + row["other_outcome"] + no_chk["total"] + row["unknown"]
        )
    tot = report["totals"]
    assert tot["in_window"] == sum(report["primary_reports"][k]["in_window"] for k in ("PASS", "PARTIAL"))
    assert tot["approved"] == sum(report["primary_reports"][k]["approved"] for k in ("PASS", "PARTIAL"))
    assert tot["unknown"] == unk["in_window_reports"]


def test_job_failed_cancelled_post_cutoff_handled_and_orphan_approval_on_active_report(
    tmp_path: Path,
) -> None:
    coverage = _load_module()
    snap = SyntheticSnapshot(tmp_path / "outcomes.db")

    snap.transition("job-failed", "review", LO + 5, from_state=None)
    _, rep_failed = snap.qa_run("job-failed", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 40)
    assert rep_failed is not None
    snap.evidence_job("job-failed", HEAD_A, rep_failed, state="failed", created_at=LO + 50, finished_at=LO + 60)

    snap.transition("job-cancelled", "review", LO + 5, from_state=None)
    _, rep_cancelled = snap.qa_run("job-cancelled", HEAD_A, result="PARTIAL", started_at=LO + 10, finished_at=LO + 40)
    assert rep_cancelled is not None
    snap.evidence_job(
        "job-cancelled", HEAD_A, rep_cancelled, state="cancelled", created_at=LO + 50, finished_at=LO + 60
    )

    snap.transition("post-cutoff-handled", "review", LO + 5, from_state=None)
    _, rep_late = snap.qa_run("post-cutoff-handled", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 40)
    assert rep_late is not None
    j_late = snap.evidence_job(
        "post-cutoff-handled", HEAD_A, rep_late, state="done", created_at=LO + 50, finished_at=LO + 80,
        handoff_comment_id="ev-503",
    )
    snap.approval("post-cutoff-handled", "ev-503", j_late, rep_late, handled_at=LO + 120)

    snap.transition("active-orphan-approval", "review", LO + 5, from_state=None)
    _, rep_orphan = snap.qa_run(
        "active-orphan-approval", HEAD_A, result="PASS", started_at=LO + 10, finished_at=LO + 40
    )
    assert rep_orphan is not None
    snap.transition("active-orphan-approval", "handed-off", LO + 45)
    snap.conn.execute(
        "INSERT INTO qa_evidence_approvals VALUES (?, 'active-orphan-approval', 'ev-504-orphan', 'missing-job', ?)",
        (REPO.lower(), rep_orphan),
    )

    path = snap.close()
    path.chmod(0o444)
    try:
        at_100 = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 100))
        _assert_invariants(at_100)
        assert at_100["primary_reports"]["PASS"]["in_window"] == 3
        assert at_100["primary_reports"]["PASS"]["other_outcomes"]["job_failed"] == 1
        assert at_100["primary_reports"]["PASS"]["pending_check"] == 1
        assert at_100["primary_reports"]["PASS"]["approved"] == 0
        assert at_100["primary_reports"]["PASS"]["unknown"] == 1
        assert at_100["primary_reports"]["PARTIAL"]["other_outcomes"]["job_cancelled"] == 1

        at_150 = coverage.build_report(path, repo=REPO, since=BASE_SINCE, until=_utc(LO + 150))
        _assert_invariants(at_150)
        assert at_150["primary_reports"]["PASS"]["approved"] == 1
        assert at_150["primary_reports"]["PASS"]["pending_check"] == 0
        assert at_150["primary_reports"]["PASS"]["unknown"] == 1
    finally:
        path.chmod(0o644)


def test_cli_rejects_invalid_bounds_without_partial_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    coverage = _load_module()
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()

    for since, until in (
        ("2026-12-15T00:00:00Z", "2026-12-08T00:00:00Z"),
        ("2026-12-08T00:00:00", "2026-12-15T00:00:00Z"),
        ("2026-12-08T00:00:00+02:00", "2026-12-15T00:00:00Z"),
    ):
        with pytest.raises(SystemExit) as exc:
            coverage.main(
                ["--project", REPO, "--db", str(db), "--since", since, "--until", until, "--format", "json"]
            )
        assert exc.value.code == 2
        assert capsys.readouterr().out == ""
