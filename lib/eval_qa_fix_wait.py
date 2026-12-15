"""Join each REVISE with its same-head QA lifecycle and fix dispatch (#5756).

Input is a frozen read-only snapshot of the dispatcher database. A review is
one REVISE verdict, keyed by project, work, head and comment. It is accepted
when the dispatcher handled it, and its fix is eligible when the accepted
review queued one. A fix job joins only on the review's head. QA runs are keyed
by `run_id` and fix jobs by job `id`, so a run or job shared by two reviews
counts once.

A review joins only QA on its own head that had not finished when it was
posted. QA and verdicts on a different head seen after it are later heads,
never part of it; those seen before its fix was dispatched are kept apart from
those seen after. Only a head first seen after the review's own is a move, a
duplicate or stale verdict is no sighting, and a head and its prefixes are one.
Rows at or after `until` are ignored, so a QA run or fix job still open then is
unfinished, and a fix created then is not yet dispatched.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from lib import epoch, eval_corpus, eval_report, types
from lib.handoff import matching_head

FIX_OUTCOMES = frozenset({"queued-review-fix", "answered-fix"})
REJECTED = frozenset({"duplicate-verdict", "stale-revise"})
STATUSES = ("joined", "no-qa", "undispatched", "unfinished-qa", "later-head",
            "not-eligible", "unaccepted", "stale-verdict", "duplicate")
_TABLES = ("verdict_heads", "handled_comments", "handled_times", "review_events",
           "qa_runs", "qa_lanes", "jobs", "job_events")


class EvalQaFixWaitError(ValueError):
    pass


@dataclass(frozen=True)
class QaRun:
    run_id: str
    head: str
    round: int
    attempt: int
    started_at: float
    finished_at: float | None
    result: str | None
    cause: str | None
    lane_retries: int


@dataclass(frozen=True)
class FixJob:
    job_id: str
    head: str | None
    attempt: int
    generation: int
    created_at: float
    finished_at: float | None
    requeues: int


@dataclass(frozen=True)
class Review:
    project: str
    work: str
    head: str
    comment_id: str
    posted_at: float
    accepted_at: float | None
    outcome: str | None
    status: str
    qa_runs: tuple[QaRun, ...]
    fix_jobs: tuple[FixJob, ...]
    later_heads: tuple[str, ...]
    later_heads_after_fix: tuple[str, ...]


def _same(left: str | None, right: str | None) -> bool:
    return bool(left and right) and matching_head(left, right) is not None


def _rows(connection: sqlite3.Connection, sql: str, *args: object) -> list[sqlite3.Row]:
    return connection.execute(sql, args).fetchall()


def _status(handled: str | None, accepted: float | None, outcome: str | None,
            qa: list[QaRun], fixes: list[FixJob], later: list[str]) -> str:
    if accepted is None:
        return "unaccepted"
    if handled == "stale-revise":
        return "stale-verdict"
    if handled == "duplicate-verdict":
        return "duplicate"
    if outcome not in FIX_OUTCOMES:
        return "not-eligible"
    if later:
        return "later-head"
    if any(run.finished_at is None for run in qa):
        return "unfinished-qa"
    if not fixes:
        return "undispatched"
    return "joined" if qa else "no-qa"


def join(connection: sqlite3.Connection, project: str, since: float | None, until: float | None) -> list[Review]:
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if missing := [table for table in _TABLES if table not in present]:
        raise EvalQaFixWaitError(f"snapshot lacks tables: {', '.join(missing)}")
    connection.row_factory = sqlite3.Row
    epoch.register(connection)
    start, stop = -math.inf if since is None else since, math.inf if until is None else until

    def closed(at: float | None) -> float | None:
        return at if at is not None and at < stop else None

    verdicts = _rows(connection, """
        SELECT v.ticket_id, v.comment_id, v.head, epoch(v.posted_at) AS posted_at, upper(v.verdict) AS verdict,
               epoch(t.handled_at) AS accepted_at, c.outcome AS handled, e.outcome
        FROM verdict_heads v
        LEFT JOIN handled_times t USING (repo, ticket_id, comment_id)
        LEFT JOIN handled_comments c USING (repo, ticket_id, comment_id)
        LEFT JOIN review_events e USING (repo, ticket_id, comment_id)
        WHERE lower(v.repo) = ? ORDER BY epoch(v.posted_at), v.comment_id""", project)
    runs = _rows(connection, """
        SELECT r.ticket_id, r.run_id, r.head, r.round, r.attempt, epoch(r.started_at) AS started_at,
               epoch(r.finished_at) AS finished_at, r.result, r.cause,
               (SELECT count(*) FROM qa_lanes l WHERE l.run_id = r.run_id AND l.attempt > 1
                AND epoch(l.started_at) < ?) AS lane_retries
        FROM qa_runs r WHERE lower(r.repo) = ? AND r.arm = 'primary' AND epoch(r.started_at) < ?
        ORDER BY epoch(r.started_at), r.run_id""", stop, project, stop)
    jobs = _rows(connection, """
        SELECT j.ticket_id, j.id, j.action, j.source_comment_id, j.head, j.attempt, j.generation,
               epoch(j.created_at) AS created_at, epoch(j.finished_at) AS finished_at,
               (SELECT count(*) FROM job_events e WHERE e.job_id = j.id AND (e.event LIKE 'requeued%' OR e.event LIKE 'released-%')
                AND epoch(e.recorded_at) < ?) AS requeues
        FROM jobs j WHERE lower(j.repo) = ? AND epoch(j.created_at) < ?
        ORDER BY epoch(j.created_at), j.id""", stop, project, stop)

    seen: dict[str, list[tuple[float, str]]] = {}
    for ticket, head, at in [(v["ticket_id"], v["head"], v["posted_at"]) for v in verdicts
                             if v["handled"] not in REJECTED] + \
            [(r["ticket_id"], r["head"], r["started_at"]) for r in runs] + \
            [(j["ticket_id"], j["head"], j["created_at"]) for j in jobs]:
        if head and at is not None and at < stop:
            seen.setdefault(ticket, []).append((at, head))
    for ticket, sightings in seen.items():
        names = {head for _, head in sightings}
        seen[ticket] = sorted((at, max((name for name in names if _same(name, head)), key=len))
                              for at, head in sightings)
    first = {(ticket, head): at for ticket, sightings in seen.items() for at, head in reversed(sightings)}

    reviews = []
    for v in verdicts:
        if v["verdict"] != "REVISE" or v["posted_at"] is None or not start <= v["posted_at"] < stop:
            continue
        ticket, head, posted = v["ticket_id"], v["head"], v["posted_at"]
        fixes = [FixJob(j["id"], j["head"], j["attempt"], j["generation"], j["created_at"],
                        closed(j["finished_at"]), j["requeues"])
                 for j in jobs if j["ticket_id"] == ticket and j["action"] == "fix"
                 and j["source_comment_id"] == v["comment_id"] and _same(j["head"], head)]
        dispatched = fixes[0].created_at if fixes else stop
        sightings = seen.get(ticket, [])
        born = min((at for at, other in sightings if _same(other, head)), default=-math.inf)
        moved = [(at, other) for at, other in sightings
                 if posted < at and not _same(other, head) and first[ticket, other] > born]
        later = list(dict.fromkeys(other for at, other in moved if at < dispatched))
        after_fix = list(dict.fromkeys(other for at, other in moved if at >= dispatched))
        qa = [QaRun(r["run_id"], r["head"], r["round"], r["attempt"], r["started_at"], end,
                    *((r["result"], r["cause"]) if end is not None else (None, None)), r["lane_retries"])
              for r in runs for end in [closed(r["finished_at"])] if r["ticket_id"] == ticket and _same(r["head"], head)
              and (r["finished_at"] is None or r["finished_at"] >= posted)]
        accepted = v["accepted_at"] if v["accepted_at"] is not None and v["accepted_at"] < stop else None
        outcome = v["outcome"] if accepted is not None else None
        reviews.append(Review(project, ticket, head, v["comment_id"], posted, accepted, outcome,
                              _status(v["handled"], accepted, outcome, qa, fixes, later),
                              tuple(qa), tuple(fixes), tuple(later), tuple(after_fix)))
    return reviews


def counts(reviews: Iterable[Review]) -> dict[str, object]:
    reviews = list(reviews)
    runs: dict[str, tuple[str, QaRun]] = {}
    fixes: dict[str, FixJob] = {}
    heads: set[tuple[str, str]] = set()
    heads_after_fix: set[tuple[str, str]] = set()
    late: set[str] = set()
    eligible: list[Review] = []
    duplicate_reviews = duplicate_fixes = 0
    statuses = dict.fromkeys(STATUSES, 0)
    for review in reviews:
        statuses[review.status] += 1
        if review.outcome in FIX_OUTCOMES:
            duplicate_reviews += any(r.work == review.work and _same(r.head, review.head) for r in eligible)
            eligible.append(review)
        duplicate_reviews += review.status == "duplicate"
        heads.update((review.work, head) for head in review.later_heads)
        heads_after_fix.update((review.work, head) for head in review.later_heads_after_fix)
        dispatched = review.fix_jobs[0].created_at if review.fix_jobs else math.inf
        for run in review.qa_runs:
            runs.setdefault(run.run_id, (review.work, run))
            if run.result is not None and run.finished_at is not None and run.finished_at > dispatched:
                late.add(run.run_id)
        duplicate_fixes += max(0, sum(job.attempt == 1 for job in review.fix_jobs) - 1)
        fixes.update((job.job_id, job) for job in review.fix_jobs)
    tries: set[tuple[str, str, int, int]] = set()
    duplicate_runs = 0
    for work, run in sorted(runs.values(), key=lambda item: (item[1].started_at, item[1].run_id)):
        duplicate_runs += (work, run.head, run.round, run.attempt) in tries
        tries.add((work, run.head, run.round, run.attempt))
    return {
        "reviews": len(reviews),
        "statuses": statuses,
        "duplicate_reviews": duplicate_reviews,
        "qa_runs": len(runs),
        "duplicate_qa_runs": duplicate_runs,
        "qa_restarts": sum(run.attempt > 1 for _, run in runs.values()),
        "lane_retries": sum(run.lane_retries for _, run in runs.values()),
        "unfinished_qa_runs": sum(run.finished_at is None for _, run in runs.values()),
        "late_results": len(late),
        "fix_jobs": len(fixes),
        "duplicate_fix_jobs": duplicate_fixes,
        "fix_restarts": sum((job.attempt > 1) + job.requeues for job in fixes.values()),
        "unfinished_fix_jobs": sum(job.finished_at is None for job in fixes.values()),
        "later_heads": len(heads),
        "later_heads_after_fix": len(heads_after_fix),
    }


def collect(db: Path, project: str, since: str | None = None, until: str | None = None) -> dict:
    window = eval_report.metric_window(since, until)
    slug = types.repo_slug(project).lower()
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        reviews = join(connection, slug, window.since, window.until)
    return {"project": slug, "since": since, "until": until, "counts": counts(reviews),
            "reviews": [asdict(review) for review in reviews]}
