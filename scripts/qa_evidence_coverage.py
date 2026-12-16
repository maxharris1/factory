#!/usr/bin/env python3
"""Read-only independent evidence review coverage for primary QA passes (#6333).

Usage (offline, read-only; writes only to stdout):

    python3 scripts/qa_evidence_coverage.py \\
        --project maxharris1/factory \\
        --db snapshot.db \\
        --since 2026-12-08T00:00:00Z \\
        --until 2026-12-15T00:00:00Z

Add `--format json` for deterministic JSON output. See
docs/architecture/qa-evidence-coverage.md for the time basis, unknowns and
redaction contract.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.qa_lane_diagnosis import parse_utc  # noqa: E402

UNAVAILABLE = "unavailable"
PASS_RESULTS = ("PASS", "PARTIAL")
KNOWN_RESULTS = frozenset({"PASS", "PARTIAL", "FAIL", "BLOCKED"})
FULL_HEAD = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")

TERMINAL_STATES = frozenset({"merged", "done", "refused", "abandoned"})
POST_GATE_STATES = frozenset(
    {
        "handed-off",
        "merge-queue",
        "waiting-external",
        "capped",
        "blocked",
        "fixing",
        "building",
        *TERMINAL_STATES,
    }
)

REVISED_OUTCOMES = frozenset(
    {
        "evidence-check-revise-reported",
        "queued-review-fix",
        "queued-fix",
        "answered-fix",
        "capped-review",
        "capped",
        "waiting-max-repeat",
        "waiting-max-unsat",
        "stale-revise",
    }
)
BLOCKED_OUTCOMES = frozenset({"evidence-check-blocked", "blocked-review", "stale-blocked"})
OTHER_OUTCOME_KEYS = ("revised", "blocked", "rejected", "job_failed", "job_cancelled", "other")
UNKNOWN_REASON_KEYS = ("incomplete_identity", "incomplete_history", "incomplete_timing", "missing_schema")

QA_RUNS_REQUIRED = {
    "run_id",
    "repo",
    "ticket_id",
    "head",
    "scope",
    "arm",
    "state",
    "result",
    "reason",
    "comment_id",
    "started_at",
    "finished_at",
}
JOBS_REQUIRED = {
    "id",
    "dedupe_key",
    "repo",
    "ticket_id",
    "action",
    "head",
    "detail",
    "state",
    "created_at",
    "finished_at",
    "handoff_comment_id",
}
APPROVALS_REQUIRED = {"repo", "ticket_id", "comment_id", "job_id", "report_id"}
HANDLED_COMMENTS_REQUIRED = {"repo", "ticket_id", "comment_id", "outcome"}
HANDLED_TIMES_REQUIRED = {"repo", "ticket_id", "comment_id", "handled_at"}
TRANSITIONS_REQUIRED = {"repo", "ticket_id", "to_state", "at"}

TIME_BASIS = {
    "report_time": "qa_runs.finished_at",
    "check_time": "jobs.created_at",
    "completion_time": "handled_times.handled_at_and_jobs.finished_at",
    "window_semantics": "half_open_utc_since_inclusive_until_exclusive",
    "cutoff_semantics": "strictly_before_until",
}
CAVEATS = {
    "absence_cause": "not_inferred_from_silence",
    "link_accessibility": "not_verified",
    "approval_correctness": "not_verified",
    "automated_audit": "distinct_from_independent_evidence_review",
}

ReportKey = tuple[str, str, str, str]
HeadKey = tuple[str, str, str]
TicketKey = tuple[str, str]
CommentKey = tuple[str, str, str]


class Snapshot(NamedTuple):
    qa_runs: list[tuple] | None
    jobs: list[tuple] | None
    approvals: list[tuple] | None
    handled_comments: dict[CommentKey, str] | None
    handled_times: dict[CommentKey, object] | None
    transitions: list[tuple] | None
    snapshot_dir: Path
    missing_tables: frozenset[str]


class ParsedEvidenceJob(NamedTuple):
    job_id: str
    repo: str
    ticket_id: str
    head: str
    report_id: str
    state: str
    created_at: float
    finished_at: float | None
    handoff_comment_id: str | None


class ReportCandidate(NamedTuple):
    result: str
    repo: str
    ticket_id: str | None
    head: str | None
    report_id: str | None
    state: str
    reason: str | None
    started_at: float
    finished_at: float
    identity_error: str | None


class JobEvaluation(NamedTuple):
    disposition: str
    other_subkind: str | None = None
    unknown_reason: str | None = None


class SupersessionCheck(NamedTuple):
    status: str
    unknown_reason: str | None = None


def _finite_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _nonempty_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _valid_head(value: object) -> str | None:
    text = _nonempty_str(value)
    if text is None:
        return None
    lowered = text.lower()
    return lowered if FULL_HEAD.fullmatch(lowered) else None


def _read(db_path: Path, repo: str) -> Snapshot:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database snapshot not found: {db_path}")
    snapshot_dir = resolved.parent
    sidecars = [Path(f"{resolved}-{suffix}") for suffix in ("wal", "shm", "journal")]
    if not any(path.exists() for path in sidecars):
        return _query(f"{resolved.as_uri()}?mode=ro&immutable=1", repo, snapshot_dir)
    with tempfile.TemporaryDirectory(prefix="qa-evidence-coverage-db-") as tmp:
        copy = Path(tmp) / resolved.name
        shutil.copyfile(resolved, copy)
        for suffix in ("wal", "journal"):
            source = Path(f"{resolved}-{suffix}")
            if source.exists():
                shutil.copyfile(source, Path(f"{copy}-{suffix}"))
        return _query(copy.as_uri(), repo, snapshot_dir)


def _query(uri: str, repo: str, snapshot_dir: Path) -> Snapshot:
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        table_specs = (
            ("qa_runs", QA_RUNS_REQUIRED),
            ("jobs", JOBS_REQUIRED),
            ("qa_evidence_approvals", APPROVALS_REQUIRED),
            ("handled_comments", HANDLED_COMMENTS_REQUIRED),
            ("handled_times", HANDLED_TIMES_REQUIRED),
            ("ticket_transitions", TRANSITIONS_REQUIRED),
        )
        columns = {
            table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for table, _ in table_specs
        }
        missing = frozenset(table for table, req in table_specs if not (req <= columns[table]))

        qa_runs = None
        if "qa_runs" not in missing:
            qa_runs = conn.execute(
                "SELECT run_id, repo, ticket_id, head, scope, arm, state, result, reason,"
                " comment_id, started_at, finished_at"
                " FROM qa_runs WHERE lower(repo) = lower(?) ORDER BY rowid",
                (repo,),
            ).fetchall()

        jobs = None
        if "jobs" not in missing:
            jobs = conn.execute(
                "SELECT id, dedupe_key, repo, ticket_id, action, head, detail, state,"
                " created_at, finished_at, handoff_comment_id"
                " FROM jobs WHERE lower(repo) = lower(?) ORDER BY rowid",
                (repo,),
            ).fetchall()

        approvals = None
        if "qa_evidence_approvals" not in missing:
            approvals = conn.execute(
                "SELECT repo, ticket_id, comment_id, job_id, report_id"
                " FROM qa_evidence_approvals WHERE lower(repo) = lower(?) ORDER BY rowid",
                (repo,),
            ).fetchall()

        handled_comments = None
        if "handled_comments" not in missing:
            handled_comments = {
                (str(r).lower(), str(t), str(c)): str(o)
                for r, t, c, o in conn.execute(
                    "SELECT repo, ticket_id, comment_id, outcome"
                    " FROM handled_comments WHERE lower(repo) = lower(?)",
                    (repo,),
                ).fetchall()
            }

        handled_times = None
        if "handled_times" not in missing:
            handled_times = {
                (str(r).lower(), str(t), str(c)): at
                for r, t, c, at in conn.execute(
                    "SELECT repo, ticket_id, comment_id, handled_at"
                    " FROM handled_times WHERE lower(repo) = lower(?)",
                    (repo,),
                ).fetchall()
            }

        transitions = None
        if "ticket_transitions" not in missing:
            transitions = conn.execute(
                "SELECT repo, ticket_id, to_state, at"
                " FROM ticket_transitions WHERE lower(repo) = lower(?) ORDER BY at, rowid",
                (repo,),
            ).fetchall()

        return Snapshot(
            qa_runs=qa_runs,
            jobs=jobs,
            approvals=approvals,
            handled_comments=handled_comments,
            handled_times=handled_times,
            transitions=transitions,
            snapshot_dir=snapshot_dir,
            missing_tables=missing,
        )
    finally:
        conn.close()


def _dedupe_report_id(dedupe_key: object, repo: str, ticket_id: str, head: str) -> str | None:
    if not isinstance(dedupe_key, str):
        return None
    prefix = f"review:{repo}\x1f{ticket_id}:"
    if not dedupe_key.startswith(prefix):
        return None
    rest = dedupe_key[len(prefix) :]
    if len(rest) <= len(head) + 1 or rest[: len(head)].lower() != head or rest[len(head)] != ":":
        return None
    tail = rest[len(head) + 1 :]
    match = re.fullmatch(r"r[0-9]+:qa-([^:\s]+)(?::[0-9]+)?", tail)
    return match.group(1) if match else None


def _load_sidecar(snapshot_dir: Path, job_id: str) -> tuple[bool, dict[str, object] | None]:
    path = snapshot_dir / "job-detail" / f"{job_id}.json"
    if not path.is_file():
        return False, None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, None
    return True, loaded if isinstance(loaded, dict) else None


def _extract_report_id(
    data: dict[str, object],
    *,
    snapshot_dir: Path,
    job_id: str,
    dedupe_key: object,
    repo: str,
    ticket_id: str,
    head: str,
) -> tuple[str | None, bool]:
    spilled = data.get("spilled")
    spilled_names = spilled if isinstance(spilled, list) and all(isinstance(x, str) for x in spilled) else []
    evidence = data.get("evidence")
    sidecar_missing = False
    if evidence is None and "evidence" in spilled_names:
        exists, spill = _load_sidecar(snapshot_dir, job_id)
        if exists:
            if spill is None:
                return None, False
            evidence = spill.get("evidence")
        else:
            sidecar_missing = True
    qa = evidence.get("qa") if isinstance(evidence, dict) else None
    report_id = _nonempty_str(qa.get("report_id")) if isinstance(qa, dict) else None
    key_report_id = _dedupe_report_id(dedupe_key, repo, ticket_id, head)
    if report_id is not None:
        if key_report_id is not None and key_report_id != report_id:
            return None, False
        return report_id, True
    if sidecar_missing and key_report_id is not None:
        return key_report_id, True
    return None, False


def _empty_result_bucket() -> dict[str, object]:
    return {
        "in_window": 0,
        "approved": 0,
        "pending_check": 0,
        "other_outcome": 0,
        "no_observed_check": {"total": 0, "terminal_absence": 0, "unresolved": 0},
        "unknown": 0,
        "superseded": 0,
        "other_outcomes": dict.fromkeys(OTHER_OUTCOME_KEYS, 0),
    }


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _classify_other_outcome(job_state: str, handled_outcome: str | None) -> str:
    if job_state == "failed":
        return "job_failed"
    if job_state == "cancelled":
        return "job_cancelled"
    if handled_outcome is None:
        return "other"
    if handled_outcome.startswith("rejected-"):
        return "rejected"
    if handled_outcome in REVISED_OUTCOMES:
        return "revised"
    if handled_outcome in BLOCKED_OUTCOMES:
        return "blocked"
    return "other"


def _evaluate_job(
    job: ParsedEvidenceJob,
    *,
    cutoff: float,
    run_started_at: float,
    approvals_by_job: dict[str, list[tuple[str, str, str, str]]],
    handled_comments: dict[CommentKey, str] | None,
    handled_times: dict[CommentKey, object] | None,
    approvals_available: bool,
) -> JobEvaluation:
    if job.created_at < run_started_at:
        return JobEvaluation("unknown", unknown_reason="incomplete_timing")

    if job.state in ("queued", "running"):
        if approvals_by_job.get(job.job_id):
            return JobEvaluation("unknown", unknown_reason="incomplete_history")
        return JobEvaluation("pending_check")

    if job.state not in ("done", "failed", "cancelled"):
        return JobEvaluation("unknown", unknown_reason="incomplete_history")

    if job.finished_at is None or job.finished_at < job.created_at:
        return JobEvaluation("unknown", unknown_reason="incomplete_timing")

    if job.finished_at >= cutoff:
        return JobEvaluation("pending_check")

    if job.state in ("failed", "cancelled"):
        if approvals_by_job.get(job.job_id):
            return JobEvaluation("unknown", unknown_reason="incomplete_history")
        return JobEvaluation("other_outcome", other_subkind=_classify_other_outcome(job.state, None))

    if not job.handoff_comment_id:
        if approvals_by_job.get(job.job_id):
            return JobEvaluation("unknown", unknown_reason="incomplete_history")
        return JobEvaluation("other_outcome", other_subkind="other")

    if handled_comments is None or handled_times is None or not approvals_available:
        return JobEvaluation("unknown", unknown_reason="missing_schema")

    ckey: CommentKey = (job.repo, job.ticket_id, job.handoff_comment_id)
    outcome = handled_comments.get(ckey)
    raw_handled_at = handled_times.get(ckey)
    job_approvals = approvals_by_job.get(job.job_id, [])

    matching_approvals = [
        row
        for row in job_approvals
        if row == (job.repo, job.ticket_id, job.handoff_comment_id, job.report_id)
    ]
    if len(matching_approvals) != len(job_approvals):
        return JobEvaluation("unknown", unknown_reason="incomplete_history")

    if outcome is None:
        if job_approvals:
            return JobEvaluation("unknown", unknown_reason="incomplete_history")
        return JobEvaluation("pending_check")

    handled_at = _finite_float(raw_handled_at)
    if handled_at is None or handled_at < job.created_at:
        return JobEvaluation("unknown", unknown_reason="incomplete_timing")

    if handled_at >= cutoff:
        return JobEvaluation("pending_check")

    if outcome == "evidence-check-approved":
        if not matching_approvals:
            return JobEvaluation("unknown", unknown_reason="incomplete_history")
        return JobEvaluation("approved")

    if matching_approvals:
        return JobEvaluation("unknown", unknown_reason="incomplete_history")

    return JobEvaluation("other_outcome", other_subkind=_classify_other_outcome("done", outcome))


def _check_supersession(
    cand: ReportCandidate,
    primary_runs: list[tuple[str, float, float | None, str]],
    cutoff: float,
) -> SupersessionCheck:
    if cand.state == "stale":
        return SupersessionCheck("superseded")
    if cand.state == "cancelled":
        reason_head = (cand.reason or "").partition(":")[0]
        if reason_head != "rerun-qa":
            return SupersessionCheck("unknown", "incomplete_history")
        replacements = [
            start
            for _st, start, _fin, cid in primary_runs
            if cid != cand.report_id and start >= cand.finished_at
        ]
        if not replacements:
            return SupersessionCheck("unknown", "incomplete_timing")
        return SupersessionCheck("superseded" if min(replacements) < cutoff else "active")
    if cand.state == "reported":
        later_non_stale = [
            start
            for st, start, _fin, cid in primary_runs
            if cid != cand.report_id and st != "stale" and cand.finished_at <= start < cutoff
        ]
        return SupersessionCheck("superseded" if later_non_stale else "active")
    return SupersessionCheck("unknown", "incomplete_history")


def build_report(db_path: Path, *, repo: str, since: datetime, until: datetime) -> dict:
    snapshot = _read(db_path, repo)
    lo, hi = since.timestamp(), until.timestamp()
    repo_lower = repo.lower()

    unknown_reasons: dict[str, int] = dict.fromkeys(UNKNOWN_REASON_KEYS, 0)

    if snapshot.qa_runs is None:
        unknown_reasons["missing_schema"] = len(snapshot.missing_tables)
        return {
            "status": UNAVAILABLE,
            "time_basis": dict(TIME_BASIS),
            "primary_reports": UNAVAILABLE,
            "totals": UNAVAILABLE,
            "rates": UNAVAILABLE,
            "observations": UNAVAILABLE,
            "unknowns": {
                "total": len(snapshot.missing_tables),
                "in_window_reports": 0,
                "unplaced_reports": 0,
                "unbound_records": 0,
                "reasons": unknown_reasons,
            },
            "caveats": dict(CAVEATS),
        }

    buckets = {kind: _empty_result_bucket() for kind in PASS_RESULTS}
    in_window_unknowns = 0
    unplaced_unknowns = 0
    unbound_unknowns = 0

    def note_unknown(scope: str, reason: str) -> None:
        nonlocal in_window_unknowns, unplaced_unknowns, unbound_unknowns
        if scope == "in_window":
            in_window_unknowns += 1
        elif scope == "unplaced":
            unplaced_unknowns += 1
        else:
            unbound_unknowns += 1
        unknown_reasons[reason] += 1

    carried_excluded = 0
    non_primary_excluded = 0
    before_window = 0
    after_window = 0

    primary_runs_by_head: dict[HeadKey, list[tuple[str, float, float | None, str]]] = defaultdict(list)
    head_activity: dict[TicketKey, list[tuple[float, str]]] = defaultdict(list)
    candidates: list[ReportCandidate] = []

    for (
        _run_id,
        raw_repo,
        raw_ticket,
        raw_head,
        raw_scope,
        raw_arm,
        raw_state,
        raw_result,
        raw_reason,
        raw_comment_id,
        raw_started_at,
        raw_finished_at,
    ) in snapshot.qa_runs:
        ticket_id = _nonempty_str(raw_ticket)
        head = _valid_head(raw_head)
        started_at = _finite_float(raw_started_at)
        finished_at = _finite_float(raw_finished_at)
        scope = _nonempty_str(raw_scope)
        arm = _nonempty_str(raw_arm)
        state = _nonempty_str(raw_state)
        result = _nonempty_str(raw_result)
        comment_id = _nonempty_str(raw_comment_id)
        reason = _nonempty_str(raw_reason)

        if ticket_id and head and started_at is not None and scope != "none":
            if started_at < hi:
                head_activity[(repo_lower, ticket_id)].append((started_at, head))
            if arm == "primary":
                primary_runs_by_head[(repo_lower, ticket_id, head)].append(
                    (state or "", started_at, finished_at, comment_id or "")
                )

        if result not in PASS_RESULTS:
            if (
                arm == "primary"
                and scope != "none"
                and state == "reported"
                and result is not None
                and result not in KNOWN_RESULTS
                and finished_at is not None
                and lo <= finished_at < hi
            ):
                note_unknown("unbound", "incomplete_history")
            continue

        if arm == "shootout":
            non_primary_excluded += 1
            continue

        if arm != "primary":
            note_unknown("unplaced", "incomplete_identity")
            continue

        if scope == "none":
            if comment_id is not None:
                note_unknown("unplaced", "incomplete_identity")
            else:
                carried_excluded += 1
            continue

        if scope is None:
            note_unknown("unplaced", "incomplete_identity")
            continue

        if started_at is None:
            note_unknown("unplaced", "incomplete_timing")
            continue

        if started_at >= hi:
            after_window += 1
            continue

        if finished_at is None or finished_at < started_at:
            note_unknown("unplaced", "incomplete_timing")
            continue

        if finished_at < lo:
            before_window += 1
            continue
        if finished_at >= hi:
            after_window += 1
            continue

        identity_error = None
        if ticket_id is None or head is None or comment_id is None:
            identity_error = "incomplete_identity"
        elif str(raw_repo).lower() != repo_lower:
            identity_error = "incomplete_identity"

        candidates.append(
            ReportCandidate(
                result=result,
                repo=repo_lower,
                ticket_id=ticket_id,
                head=head,
                report_id=comment_id,
                state=state or "",
                reason=reason,
                started_at=started_at,
                finished_at=finished_at,
                identity_error=identity_error,
            )
        )

    evidence_jobs_by_report: dict[ReportKey, list[ParsedEvidenceJob]] = defaultdict(list)
    evidence_jobs_by_id: dict[str, ParsedEvidenceJob] = {}
    post_cutoff_evidence_job_ids: set[str] = set()
    unbindable_heads: set[HeadKey] = set()

    if snapshot.jobs is not None:
        for (
            raw_job_id,
            dedupe_key,
            raw_repo,
            raw_ticket,
            raw_action,
            raw_head,
            raw_detail,
            raw_state,
            raw_created_at,
            raw_finished_at,
            raw_handoff_id,
        ) in snapshot.jobs:
            job_id = _nonempty_str(raw_job_id)
            ticket_id = _nonempty_str(raw_ticket)
            action = _nonempty_str(raw_action)
            head = _valid_head(raw_head)
            state = _nonempty_str(raw_state) or ""
            created_at = _finite_float(raw_created_at)
            finished_at = _finite_float(raw_finished_at)
            handoff_id = _nonempty_str(raw_handoff_id)

            is_evidence = False
            detail_obj: dict[str, object] | None = None
            if action == "review":
                if raw_detail is not None:
                    try:
                        parsed = json.loads(raw_detail)
                    except (TypeError, ValueError):
                        if created_at is None or created_at < hi:
                            note_unknown("unbound", "incomplete_identity")
                            if ticket_id and head:
                                unbindable_heads.add((repo_lower, ticket_id, head))
                        continue
                    if not isinstance(parsed, dict):
                        if created_at is None or created_at < hi:
                            note_unknown("unbound", "incomplete_identity")
                            if ticket_id and head:
                                unbindable_heads.add((repo_lower, ticket_id, head))
                        continue
                    detail_obj = parsed
                    source_val = detail_obj.get("source")
                    spilled = detail_obj.get("spilled")
                    if source_val is None and isinstance(spilled, list) and "source" in spilled and job_id:
                        _exists, spill = _load_sidecar(snapshot.snapshot_dir, job_id)
                        if spill is not None:
                            source_val = spill.get("source")
                    is_evidence = source_val == "qa-evidence"

            if not is_evidence:
                if (
                    ticket_id
                    and head
                    and created_at is not None
                    and created_at < hi
                    and action in ("qa", "review", "fix", "build")
                ):
                    head_activity[(repo_lower, ticket_id)].append((created_at, head))
                continue

            if created_at is None:
                note_unknown("unbound", "incomplete_timing")
                if ticket_id and head:
                    unbindable_heads.add((repo_lower, ticket_id, head))
                continue

            if created_at >= hi:
                if job_id is not None:
                    post_cutoff_evidence_job_ids.add(job_id)
                continue

            if job_id is None or ticket_id is None or head is None or detail_obj is None:
                note_unknown("unbound", "incomplete_identity")
                if ticket_id and head:
                    unbindable_heads.add((repo_lower, ticket_id, head))
                continue

            report_id, ok = _extract_report_id(
                detail_obj,
                snapshot_dir=snapshot.snapshot_dir,
                job_id=job_id,
                dedupe_key=dedupe_key,
                repo=repo_lower,
                ticket_id=ticket_id,
                head=head,
            )
            if not ok or report_id is None:
                note_unknown("unbound", "incomplete_identity")
                unbindable_heads.add((repo_lower, ticket_id, head))
                continue

            parsed_job = ParsedEvidenceJob(
                job_id=job_id,
                repo=repo_lower,
                ticket_id=ticket_id,
                head=head,
                report_id=report_id,
                state=state,
                created_at=created_at,
                finished_at=finished_at,
                handoff_comment_id=handoff_id,
            )
            evidence_jobs_by_id[job_id] = parsed_job
            evidence_jobs_by_report[(repo_lower, ticket_id, head, report_id)].append(parsed_job)

    approvals_by_job: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    orphan_approval_reports: set[tuple[str, str, str]] = set()
    if snapshot.approvals is not None:
        for raw_repo, raw_ticket, raw_comment_id, raw_job_id, raw_report_id in snapshot.approvals:
            ticket_id = _nonempty_str(raw_ticket)
            comment_id = _nonempty_str(raw_comment_id)
            job_id = _nonempty_str(raw_job_id)
            report_id = _nonempty_str(raw_report_id)
            if ticket_id is None or comment_id is None or job_id is None or report_id is None:
                note_unknown("unbound", "incomplete_identity")
                continue
            if job_id in post_cutoff_evidence_job_ids:
                continue
            if snapshot.jobs is not None and job_id not in evidence_jobs_by_id:
                if snapshot.handled_times is not None:
                    h_at = _finite_float(snapshot.handled_times.get((repo_lower, ticket_id, comment_id)))
                    if h_at is not None and h_at >= hi:
                        continue
                note_unknown("unbound", "incomplete_history")
                orphan_approval_reports.add((repo_lower, ticket_id, report_id))
                continue
            approvals_by_job[job_id].append((str(raw_repo).lower(), ticket_id, comment_id, report_id))

    transitions_by_ticket: dict[TicketKey, list[tuple[float, str]]] = defaultdict(list)
    bad_transition_tickets: set[TicketKey] = set()
    if snapshot.transitions is not None:
        for _r, raw_ticket, raw_to_state, raw_at in snapshot.transitions:
            ticket_id = _nonempty_str(raw_ticket)
            to_state = _nonempty_str(raw_to_state)
            at = _finite_float(raw_at)
            if ticket_id is None:
                continue
            tkey = (repo_lower, ticket_id)
            if to_state is None or at is None:
                bad_transition_tickets.add(tkey)
                continue
            if at < hi:
                transitions_by_ticket[tkey].append((at, to_state))

    grouped_reports: dict[ReportKey, list[ReportCandidate]] = defaultdict(list)
    invalid_candidates: list[ReportCandidate] = []
    for cand in candidates:
        if cand.identity_error is not None:
            invalid_candidates.append(cand)
        else:
            assert cand.ticket_id is not None and cand.head is not None and cand.report_id is not None
            grouped_reports[(cand.repo, cand.ticket_id, cand.head, cand.report_id)].append(cand)

    for cand in invalid_candidates:
        bucket = buckets[cand.result]
        bucket["in_window"] = int(bucket["in_window"]) + 1
        bucket["unknown"] = int(bucket["unknown"]) + 1
        note_unknown("in_window", cand.identity_error or "incomplete_identity")

    evidence_jobs_in_window = 0
    duplicate_evidence_jobs = 0

    for rkey, group in grouped_reports.items():
        results = {item.result for item in group}
        if len(results) > 1:
            note_unknown("unplaced", "incomplete_history")
            continue
        cand = group[-1]
        bucket = buckets[cand.result]
        hkey: HeadKey = (cand.repo, cand.ticket_id or "", cand.head or "")
        tkey: TicketKey = (cand.repo, cand.ticket_id or "")

        supersession = _check_supersession(cand, primary_runs_by_head[hkey], hi)
        if supersession.status == "superseded":
            bucket["superseded"] = int(bucket["superseded"]) + 1
            continue
        if supersession.status == "unknown":
            bucket["in_window"] = int(bucket["in_window"]) + 1
            bucket["unknown"] = int(bucket["unknown"]) + 1
            note_unknown("in_window", supersession.unknown_reason or "incomplete_history")
            continue

        bucket["in_window"] = int(bucket["in_window"]) + 1

        if snapshot.jobs is None:
            bucket["unknown"] = int(bucket["unknown"]) + 1
            note_unknown("in_window", "missing_schema")
            continue

        bound_jobs = evidence_jobs_by_report.get(rkey, [])
        if bound_jobs:
            evidence_jobs_in_window += len(bound_jobs)
            if len(bound_jobs) > 1:
                duplicate_evidence_jobs += len(bound_jobs) - 1

            evaluated = [
                _evaluate_job(
                    job,
                    cutoff=hi,
                    run_started_at=cand.started_at,
                    approvals_by_job=approvals_by_job,
                    handled_comments=snapshot.handled_comments,
                    handled_times=snapshot.handled_times,
                    approvals_available=snapshot.approvals is not None,
                )
                for job in bound_jobs
            ]
            if any(ev.disposition == "approved" for ev in evaluated):
                bucket["approved"] = int(bucket["approved"]) + 1
            elif any(ev.disposition == "unknown" for ev in evaluated):
                reason = next(
                    ev.unknown_reason
                    for ev in evaluated
                    if ev.disposition == "unknown" and ev.unknown_reason
                )
                bucket["unknown"] = int(bucket["unknown"]) + 1
                note_unknown("in_window", reason)
            elif hkey in unbindable_heads:
                bucket["unknown"] = int(bucket["unknown"]) + 1
                note_unknown("in_window", "incomplete_identity")
            elif any(ev.disposition == "pending_check" for ev in evaluated):
                bucket["pending_check"] = int(bucket["pending_check"]) + 1
            else:
                bucket["other_outcome"] = int(bucket["other_outcome"]) + 1
                subkinds = [
                    (job.finished_at or job.created_at, ev.other_subkind)
                    for job, ev in zip(bound_jobs, evaluated, strict=True)
                    if ev.disposition == "other_outcome" and ev.other_subkind is not None
                ]
                subkind = max(subkinds, key=lambda item: item[0])[1] if subkinds else "other"
                others = bucket["other_outcomes"]
                assert isinstance(others, dict)
                others[subkind] += 1
            continue

        if hkey in unbindable_heads:
            bucket["unknown"] = int(bucket["unknown"]) + 1
            note_unknown("in_window", "incomplete_identity")
            continue

        if (cand.repo, cand.ticket_id or "", cand.report_id or "") in orphan_approval_reports:
            bucket["unknown"] = int(bucket["unknown"]) + 1
            note_unknown("in_window", "incomplete_history")
            continue

        moved_head = any(
            at >= cand.finished_at and other_head != cand.head
            for at, other_head in head_activity.get(tkey, ())
        )
        if snapshot.transitions is None:
            if moved_head:
                no_check = bucket["no_observed_check"]
                assert isinstance(no_check, dict)
                no_check["total"] += 1
                no_check["terminal_absence"] += 1
            else:
                bucket["unknown"] = int(bucket["unknown"]) + 1
                note_unknown("in_window", "missing_schema")
            continue

        if tkey in bad_transition_tickets:
            bucket["unknown"] = int(bucket["unknown"]) + 1
            note_unknown("in_window", "incomplete_timing")
            continue

        t_rows = transitions_by_ticket.get(tkey, [])
        if not t_rows and not moved_head:
            bucket["unknown"] = int(bucket["unknown"]) + 1
            note_unknown("in_window", "incomplete_history")
            continue

        is_terminal = moved_head or any(
            to_state in TERMINAL_STATES or (at >= cand.finished_at and to_state in POST_GATE_STATES)
            for at, to_state in t_rows
        )
        no_check = bucket["no_observed_check"]
        assert isinstance(no_check, dict)
        no_check["total"] += 1
        if is_terminal:
            no_check["terminal_absence"] += 1
        else:
            no_check["unresolved"] += 1

    totals = {
        "in_window": sum(int(buckets[k]["in_window"]) for k in PASS_RESULTS),
        "approved": sum(int(buckets[k]["approved"]) for k in PASS_RESULTS),
        "pending_check": sum(int(buckets[k]["pending_check"]) for k in PASS_RESULTS),
        "other_outcome": sum(int(buckets[k]["other_outcome"]) for k in PASS_RESULTS),
        "no_observed_check": {
            "total": sum(buckets[k]["no_observed_check"]["total"] for k in PASS_RESULTS),
            "terminal_absence": sum(buckets[k]["no_observed_check"]["terminal_absence"] for k in PASS_RESULTS),
            "unresolved": sum(buckets[k]["no_observed_check"]["unresolved"] for k in PASS_RESULTS),
        },
        "unknown": sum(int(buckets[k]["unknown"]) for k in PASS_RESULTS),
        "superseded": sum(int(buckets[k]["superseded"]) for k in PASS_RESULTS),
    }

    def _rates_for(row: dict) -> dict[str, float | None]:
        resolved = row["approved"] + row["other_outcome"] + row["no_observed_check"]["terminal_absence"]
        return {
            "approved_over_in_window": _rate(row["approved"], row["in_window"]),
            "approved_over_resolved": _rate(row["approved"], resolved),
        }

    if snapshot.missing_tables and unknown_reasons["missing_schema"] == 0:
        for _ in snapshot.missing_tables:
            note_unknown("unbound", "missing_schema")

    unknown_total = in_window_unknowns + unplaced_unknowns + unbound_unknowns

    return {
        "status": "ok",
        "time_basis": dict(TIME_BASIS),
        "primary_reports": buckets,
        "totals": totals,
        "rates": {
            "PASS": _rates_for(buckets["PASS"]),
            "PARTIAL": _rates_for(buckets["PARTIAL"]),
            "total": _rates_for(totals),
        },
        "observations": {
            "evidence_jobs_in_window_reports": evidence_jobs_in_window,
            "duplicate_evidence_jobs": duplicate_evidence_jobs,
            "carried_no_run_passes_excluded": carried_excluded,
            "non_primary_passes_excluded": non_primary_excluded,
            "outside_window_passes": {
                "before_window": before_window,
                "after_window": after_window,
            },
        },
        "unknowns": {
            "total": unknown_total,
            "in_window_reports": in_window_unknowns,
            "unplaced_reports": unplaced_unknowns,
            "unbound_records": unbound_unknowns,
            "reasons": unknown_reasons,
        },
        "caveats": dict(CAVEATS),
    }


def _fmt_rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def render_text(report: dict) -> str:
    lines = ["QA evidence review coverage"]
    if report["status"] != "ok":
        lines.append(f"status: {report['status']}")
        reasons = ", ".join(f"{k}={v}" for k, v in report["unknowns"]["reasons"].items())
        lines.append(f"unknowns: total={report['unknowns']['total']} ({reasons})")
        lines.append(
            "caveats: absence_cause=not_inferred_from_silence"
            " link_accessibility=not_verified approval_correctness=not_verified"
        )
        return "\n".join(lines) + "\n"

    tb = report["time_basis"]
    lines.append(
        f"time_basis: report={tb['report_time']} check={tb['check_time']}"
        f" completion={tb['completion_time']} window={tb['window_semantics']}"
    )
    for kind in PASS_RESULTS:
        row = report["primary_reports"][kind]
        no_chk = row["no_observed_check"]
        rates = report["rates"][kind]
        lines.append(
            f"{kind}: in_window={row['in_window']} approved={row['approved']}"
            f" pending_check={row['pending_check']} other_outcome={row['other_outcome']}"
            f" no_observed_check={no_chk['total']}"
            f" (terminal_absence={no_chk['terminal_absence']}, unresolved={no_chk['unresolved']})"
            f" unknown={row['unknown']} superseded={row['superseded']}"
            f" approved_rate={_fmt_rate(rates['approved_over_in_window'])}"
            f" approved_over_resolved={_fmt_rate(rates['approved_over_resolved'])}"
        )
    tot = report["totals"]
    t_no_chk = tot["no_observed_check"]
    t_rates = report["rates"]["total"]
    lines.append(
        f"total: in_window={tot['in_window']} approved={tot['approved']}"
        f" pending_check={tot['pending_check']} other_outcome={tot['other_outcome']}"
        f" no_observed_check={t_no_chk['total']}"
        f" (terminal_absence={t_no_chk['terminal_absence']}, unresolved={t_no_chk['unresolved']})"
        f" unknown={tot['unknown']} superseded={tot['superseded']}"
        f" approved_rate={_fmt_rate(t_rates['approved_over_in_window'])}"
        f" approved_over_resolved={_fmt_rate(t_rates['approved_over_resolved'])}"
    )
    obs = report["observations"]
    lines.append(
        f"observations: evidence_jobs={obs['evidence_jobs_in_window_reports']}"
        f" duplicate_jobs={obs['duplicate_evidence_jobs']}"
        f" carried_excluded={obs['carried_no_run_passes_excluded']}"
        f" non_primary_excluded={obs['non_primary_passes_excluded']}"
        f" before_window={obs['outside_window_passes']['before_window']}"
        f" after_window={obs['outside_window_passes']['after_window']}"
    )
    unk = report["unknowns"]
    reasons = ", ".join(f"{k}={v}" for k, v in unk["reasons"].items())
    lines.append(
        f"unknowns: total={unk['total']} in_window_reports={unk['in_window_reports']}"
        f" unplaced_reports={unk['unplaced_reports']} unbound_records={unk['unbound_records']}"
        f" ({reasons})"
    )
    cav = report["caveats"]
    lines.append(
        f"caveats: absence_cause={cav['absence_cause']}"
        f" link_accessibility={cav['link_accessibility']}"
        f" approval_correctness={cav['approval_correctness']}"
        f" automated_audit={cav['automated_audit']}"
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--project", required=True, help="Repository slug (owner/repo).")
    parser.add_argument(
        "--db", type=Path, required=True, help="Frozen Factory SQLite snapshot opened read-only."
    )
    parser.add_argument("--since", required=True, help="Window start, inclusive (UTC ISO-8601).")
    parser.add_argument("--until", required=True, help="Window end, exclusive cutoff (UTC ISO-8601).")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        since, until = parse_utc(args.since), parse_utc(args.until)
        if since >= until:
            raise ValueError("--since must be earlier than --until")
        report = build_report(args.db, repo=args.project, since=since, until=until)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
