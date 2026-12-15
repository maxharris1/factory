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

The what-if (#5758) replays each joined review with the QA gate releasing W
minutes after the REVISE. The fix moves earlier only through QA-only seconds
(QA-only and unknown for the upper bound) running back from its observed
dispatch, and keeps the observed lag between gate release and dispatch, so
time another gate held never moves. A known blocker, including every slot held
by a placed job, outranks every unknown, so neither bound crosses it. A review
held by an approval or an answered fix keeps its observed dispatch. Evidence is
only the review's own head: a result landing after the moved dispatch is late,
and a delayed finding when it is a product FAIL. It is superseded once the fix's next head would have been pushed,
the observed push shifted by the time the dispatch moved; with no next head
seen, its supersession is unknown. Duplicated cost is recorded lane time after
the moved dispatch, and run wall-clock is a separate estimate for runs without
complete lane times.

Controls (#5759) replay four known-answer reviews through the same partition
and what-if: no free slot, simultaneous events, a late product FAIL and a clean
lane retry. The recommendation for a prospective test is withheld while a
control fails, a fix recipient has no slot count, fewer than MIN_INCLUDED
joined reviews carry a QA outcome (PASS, PARTIAL or FAIL), or those fall under
MIN_COVERAGE of the reviews that could have joined; the reasons count joined
reviews with no outcome. It names the shortest wait whose lower bound recovers
time and whose upper bound has no delayed finding at all, and is withheld when
only unknown time would be recovered.
"""

from __future__ import annotations

import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from lib import epoch, eval_corpus, eval_report, types
from lib.dispatch.constants import REVISE_ROUND_STATES
from lib.handoff import matching_head

FIX_OUTCOMES = frozenset({"queued-review-fix", "answered-fix"})
QA_OUTCOMES = frozenset({"PASS", "PARTIAL", "FAIL"})
REJECTED = ("duplicate-", "stale-")
STATUSES = ("joined", "no-qa", "undispatched", "unfinished-qa", "later-head",
            "not-eligible", "unaccepted", "stale-verdict", "duplicate")
WAITS = (5, 10, 20)
SMALL_SAMPLE = 10
MIN_INCLUDED = 5
MIN_COVERAGE = 0.8
COVERED = ("joined", "undispatched", "unfinished-qa", "later-head")
BOUNDS = {"lower": frozenset({"qa_only"}), "upper": frozenset({"qa_only", "unknown"})}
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
    timeout_seconds: int | None = None
    lanes: tuple[tuple[float, float | None], ...] = ()


@dataclass(frozen=True)
class FixJob:
    job_id: str
    head: str | None
    attempt: int
    generation: int
    created_at: float
    finished_at: float | None
    requeues: int
    recipient: str = ""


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
    next_head_at: float | None = None


def _same(left: str | None, right: str | None) -> bool:
    return bool(left and right) and matching_head(left, right) is not None


def _rows(connection: sqlite3.Connection, sql: str, *args: object) -> list[sqlite3.Row]:
    return connection.execute(sql, args).fetchall()


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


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
    present = _tables(connection)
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
               epoch(r.finished_at) AS finished_at, r.result, r.cause, j.timeout_seconds,
               (SELECT count(*) FROM qa_lanes l WHERE l.run_id = r.run_id AND l.attempt > 1
                AND epoch(l.started_at) < ?) AS lane_retries
        FROM qa_runs r LEFT JOIN jobs j ON j.id = r.job_id AND j.action = 'qa'
            AND lower(j.repo) = lower(r.repo) AND j.ticket_id = r.ticket_id AND epoch(j.created_at) < ?
        WHERE lower(r.repo) = ? AND r.arm = 'primary' AND epoch(r.started_at) < ?
        ORDER BY epoch(r.started_at), r.run_id""", stop, stop, project, stop)
    jobs = _rows(connection, """
        SELECT j.ticket_id, j.id, j.action, j.recipient, j.source_comment_id, j.head, j.attempt, j.generation,
               epoch(j.created_at) AS created_at, epoch(j.finished_at) AS finished_at,
               (SELECT count(*) FROM job_events e WHERE e.job_id = j.id AND (e.event LIKE 'requeued%' OR e.event LIKE 'released-%')
                AND epoch(e.recorded_at) < ?) AS requeues
        FROM jobs j WHERE lower(j.repo) = ? AND epoch(j.created_at) < ?
        ORDER BY epoch(j.created_at), j.id""", stop, project, stop)
    lanes: dict[str, list[tuple[float, float | None]]] = defaultdict(list)
    for run_id, started, finished in _rows(connection, """
            SELECT run_id, epoch(started_at), epoch(finished_at) FROM qa_lanes
            WHERE epoch(started_at) < ? ORDER BY epoch(started_at), lane_id""", stop):
        lanes[run_id].append((started, closed(finished)))

    seen: dict[str, list[tuple[float, str]]] = {}
    for ticket, head, at in [(v["ticket_id"], v["head"], v["posted_at"]) for v in verdicts
                             if not (v["handled"] or "").startswith(REJECTED)] + \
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
                        closed(j["finished_at"]), j["requeues"], j["recipient"])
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
                    *((r["result"], r["cause"]) if end is not None else (None, None)), r["lane_retries"],
                    r["timeout_seconds"], tuple(lanes[r["run_id"]]))
              for r in runs for end in [closed(r["finished_at"])] if r["ticket_id"] == ticket and _same(r["head"], head)
              and (r["finished_at"] is None or r["finished_at"] >= posted)]
        accepted = v["accepted_at"] if v["accepted_at"] is not None and v["accepted_at"] < stop else None
        outcome = v["outcome"] if accepted is not None else None
        reviews.append(Review(project, ticket, head, v["comment_id"], posted, accepted, outcome,
                              _status(v["handled"], accepted, outcome, qa, fixes, later),
                              tuple(qa), tuple(fixes), tuple(later), tuple(after_fix),
                              min((at for at, _ in moved if at >= dispatched), default=None)))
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


@dataclass(frozen=True)
class Interval:
    start: float
    end: float
    kind: str


def _sweep(intervals: Iterable[Interval]) -> Iterator[tuple[float, float, Counter[str]]]:
    events: dict[float, Counter[str]] = defaultdict(Counter)
    for span in intervals:
        if span.start < span.end:
            events[span.start][span.kind] += 1
            events[span.end][span.kind] -= 1
    active: Counter[str] = Counter()
    previous = None
    for at in sorted(events):
        if previous is not None and any(active.values()):
            yield previous, at, active
        active.update(events[at])
        previous = at


def _workers(connection: sqlite3.Connection, stop: float) -> dict[str, list[Interval]]:
    placements: dict[tuple[str, str], list[float]] = defaultdict(list)
    if "account_placements" in _tables(connection):
        for job, harness, placed in _rows(connection, """
                SELECT job_id, harness, epoch(placed_at) FROM account_placements WHERE epoch(placed_at) < ?""", stop):
            placements[job, harness].append(placed)
    workers: dict[str, list[Interval]] = defaultdict(list)
    for job, recipient, created, finished, state in _rows(connection, """
            SELECT id, recipient, epoch(created_at), epoch(finished_at), state FROM jobs
            WHERE action IN ('plan', 'build', 'fix') AND epoch(created_at) < ?""", stop):
        end = stop if finished is None else min(finished, stop)
        starts = placements.get((job, recipient), ())
        if (len(starts) == 1 and created <= starts[0] <= end
                and (finished is not None or state == "running")):
            workers[recipient].append(Interval(starts[0], end, "busy"))
        else:
            workers[recipient].append(Interval(created, end, "unknown"))
    return workers


def _blockers(
    connection: sqlite3.Connection, project: str, stop: float,
) -> dict[str, list[tuple[str | None, Interval]]]:
    if not {"ci_job_history", "ticket_transitions"} <= _tables(connection):
        return defaultdict(lambda: [(None, Interval(-math.inf, stop, "unknown"))])
    blockers: dict[str, list[tuple[str | None, Interval]]] = defaultdict(list)
    # The CI board refreshes seen_at on every poll, even for completed jobs.
    for work, head, start, end in _rows(connection, """
            SELECT ticket_id, head, coalesce(epoch(queued_at), epoch(started_at)), epoch(completed_at)
            FROM ci_job_history WHERE lower(repo) = ?
              AND coalesce(epoch(queued_at), epoch(started_at), epoch(completed_at), epoch(seen_at)) < ?""",
            project, stop):
        finish = stop if end is None else min(end, stop)
        if start is None or finish < start:
            span = Interval(-math.inf, finish, "unknown")
        else:
            span = Interval(start, finish, "other_blocker")
        blockers[work].append((head, span))
    for work, state, start, end in _rows(connection, """
            SELECT ticket_id, to_state, epoch(at),
                   lead(epoch(at), 1, ?) OVER (PARTITION BY ticket_id ORDER BY epoch(at), id)
            FROM ticket_transitions WHERE lower(repo) = ? AND epoch(at) < ?""", stop, project, stop):
        if state not in REVISE_ROUND_STATES:
            blockers[work].append((None, Interval(start, end, "other_blocker")))
    return blockers


def partition(review: Review, workers: Iterable[Interval], blockers: Iterable[Interval],
              slots: int | None, stop: float) -> list[Interval]:
    if (review.accepted_at is None or review.outcome not in FIX_OUTCOMES or not review.qa_runs
            or review.status in ("duplicate", "stale-verdict")):
        return []
    fix = review.fix_jobs[0] if review.fix_jobs else None
    end = fix.created_at if fix else stop
    start = review.accepted_at if review.posted_at <= review.accepted_at < end else review.posted_at
    spans = [span for source in (workers, blockers) for span in source if span.start < end and span.end > start]
    for run in review.qa_runs:
        left = max(start, run.started_at)
        finished = run.finished_at if run.finished_at is not None else math.inf
        right = min(end, finished)
        if not math.isfinite(right):
            continue
        deadline = review.posted_at + run.timeout_seconds if run.timeout_seconds is not None else math.inf
        release = min(finished, deadline)
        gate_end = release if release <= end else left
        spans.append(Interval(left, gate_end, "qa"))
        spans.append(Interval(max(left, gate_end), right, "uncertain_qa"))
    result = []
    for left, right, active in _sweep(spans):
        if not (active["qa"] or active["uncertain_qa"]):
            continue
        if active["other_blocker"]:
            kind = "other_blocker"
        elif slots is not None and active["busy"] >= slots:
            kind = "no_capacity"
        elif (not active["qa"] or active["unknown"] or slots is None or not fix
                or review.later_heads or review.accepted_at < review.posted_at):
            kind = "unknown"
        else:
            kind = "qa_only"
        result.append(Interval(left, right, kind))
    return result


def _seconds(groups: Iterable[list[Interval]]) -> dict[str, float]:
    seconds = dict.fromkeys(("unknown", "other_blocker", "no_capacity", "qa_only"), 0.0)
    for group in groups:
        for left, right, active in _sweep(group):
            kind = next(label for label in seconds if active[label])
            seconds[kind] += right - left
    return {"overlap": sum(seconds.values()), **seconds}


def _dispatch(spans: list[Interval], gap: list[Interval], gate: float, fix_at: float, release: float,
              kinds: frozenset[str]) -> float:
    at = fix_at
    for span in reversed(gap):
        if span.end != at or span.kind not in kinds:
            break
        at = span.start
    if at != gate:
        return fix_at
    for span in reversed([span for span in spans if span.start < gate]):
        if span.end != at or span.kind not in kinds:
            break
        at = span.start
    return min(fix_at, max(at, release) + fix_at - gate)


def _held(review: Review, approvals: Iterable[float]) -> str | None:
    if review.outcome == "answered-fix":
        return "answered"
    if any(review.posted_at <= at < review.fix_jobs[0].created_at for at in approvals):
        return "approval"
    return None


def dispatches(review: Review, workers: list[Interval], blockers: list[Interval], slots: int | None,
               stop: float, held: str | None) -> dict[str, object]:
    fix_at = review.fix_jobs[0].created_at
    spans = partition(review, workers, blockers, slots, stop)
    gate = min(fix_at, max(min(run.finished_at, math.inf if run.timeout_seconds is None
                               else review.posted_at + run.timeout_seconds) for run in review.qa_runs))
    probe = replace(review.qa_runs[0], started_at=gate, finished_at=fix_at, timeout_seconds=None)
    gap = partition(replace(review, qa_runs=(probe,)), workers, blockers, slots, stop)
    return {"unchanged": fix_at, **{
        f"{wait}m": {bound: fix_at if held else
                     _dispatch(spans, gap, gate, fix_at, review.posted_at + wait * 60, kinds)
                     for bound, kinds in BOUNDS.items()}
        for wait in WAITS}}


def _finding(run: QaRun) -> bool:
    return run.result == "FAIL" and run.cause != "drift"


def _duplicated(run: QaRun, at: float) -> tuple[float, float]:
    if run.lanes and all(end is not None for _, end in run.lanes):
        return sum(max(0.0, end - max(start, at)) for start, end in run.lanes), 0.0
    return 0.0, max(0.0, run.finished_at - max(run.started_at, at))


def _scenario(cases: Iterable[tuple[Review, float]]) -> dict[str, float]:
    recovered: dict[str, list[Interval]] = defaultdict(list)
    earliest: dict[str, tuple[QaRun, float, float | None]] = {}
    moved = rerun_risks = 0
    for review, at in cases:
        fix_at = review.fix_jobs[0].created_at
        moved += at < fix_at
        recovered[review.work].append(Interval(at, fix_at, "recovered"))
        rerun_risks += any(_finding(run) and run.finished_at > at for run in review.qa_runs)
        pushed = None if review.next_head_at is None else review.next_head_at - (fix_at - at)
        for run in review.qa_runs:
            if run.run_id not in earliest or at < earliest[run.run_id][1]:
                earliest[run.run_id] = (run, at, pushed)
    results = [case for case in earliest.values() if case[0].result is not None]
    late = [(run, pushed) for run, at, pushed in results if run.finished_at > at]
    duplicated = [_duplicated(run, at) for run, at, _ in earliest.values()]
    return {
        "moved": moved,
        "recovered_seconds": sum(right - left for group in recovered.values() for left, right, _ in _sweep(group)),
        "credited_results": len(results) - len(late),
        "late_results": len(late),
        "delayed_findings": sum(_finding(run) for run, _ in late),
        "superseded_results": sum(pushed is not None and run.finished_at > pushed for run, pushed in late),
        "supersession_unknown": sum(pushed is None for _, pushed in late),
        "duplicated_lane_seconds": sum(lane for lane, _ in duplicated),
        "estimated_duplicated_run_seconds": sum(run for _, run in duplicated),
        "rerun_risks": rerun_risks,
    }


def what_if(cases: Iterable[tuple[Review, dict | None, str | None]]) -> dict[str, object]:
    cases = list(cases)
    excluded = Counter(review.status for review, _, _ in cases if review.status != "joined")
    joined = [(review, times) for review, times, _ in cases if review.status == "joined"]
    return {
        "sample": {"reviews": len(cases), "included": len(joined), "small": len(joined) < SMALL_SAMPLE,
                   "results": sum(any(run.result in QA_OUTCOMES for run in review.qa_runs) for review, _ in joined),
                   "excluded": dict(sorted(excluded.items())),
                   "held": dict(sorted(Counter(held for _, _, held in cases if held).items()))},
        "unchanged": _scenario((review, times["unchanged"]) for review, times in joined),
        **{f"{wait}m": {bound: _scenario((review, times[f"{wait}m"][bound]) for review, times in joined)
                        for bound in BOUNDS} for wait in WAITS},
    }


def _control(finish: float, result: str, fix_at: float, lane_retries: int = 0) -> Review:
    head = "c" * 40
    run = QaRun("qa", head, 1, 1, -100.0, finish, result, None, lane_retries)
    return Review("control", "1", head, "revise", 0.0, 0.0, "queued-review-fix", "joined", (run,),
                  (FixJob("fix", head, 1, 1, fix_at, None, 0, "builder"),), (), ())


def _observe(review: Review, workers: list[Interval]) -> dict[str, object]:
    report = what_if([(review, dispatches(review, workers, [], 1, math.inf, None), None)])
    scenarios = {"unchanged": report["unchanged"], **{f"{wait}m": report[f"{wait}m"]["lower"] for wait in WAITS}}
    tally = counts([review])
    return {"partition": _seconds([partition(review, workers, (), 1, math.inf)]),
            **{key: tally[key] for key in ("qa_runs", "qa_restarts", "lane_retries")},
            **{key: {name: scenario[key] for name, scenario in scenarios.items()}
               for key in ("recovered_seconds", "delayed_findings", "credited_results")}}


def controls() -> dict[str, dict[str, object]]:
    def seconds(**kinds: float) -> dict[str, float]:
        return {"overlap": sum(kinds.values()), "unknown": 0.0, "other_blocker": 0.0,
                "no_capacity": 0.0, "qa_only": 0.0, **kinds}

    def waits(unchanged: float, *values: float) -> dict[str, float]:
        return {"unchanged": unchanged, **{f"{wait}m": value for wait, value in zip(WAITS, values)}}

    cases = {
        "no-slot": (_control(1200, "PASS", 1200), [Interval(-100, 1200, "busy")], {
            "partition": seconds(no_capacity=1200), "recovered_seconds": waits(0, 0, 0, 0)}),
        "simultaneous": (_control(0, "PASS", 0), [], {
            "partition": seconds(), "recovered_seconds": waits(0, 0, 0, 0), "credited_results": waits(1, 1, 1, 1)}),
        "late-defect": (_control(900, "FAIL", 900), [], {
            "recovered_seconds": waits(0, 600, 300, 0), "delayed_findings": waits(0, 1, 1, 0)}),
        "clean-retry": (_control(900, "PASS", 900, lane_retries=1), [], {
            "qa_runs": 1, "qa_restarts": 0, "lane_retries": 1, "delayed_findings": waits(0, 0, 0, 0)}),
    }
    results = {}
    for name, (review, workers, expected) in cases.items():
        observed = _observe(review, workers)
        observed = {key: observed[key] for key in expected}
        results[name] = {"passed": observed == expected, "expected": expected, "observed": observed}
    return results


def recommend(statuses: Mapping[str, int], report: Mapping, checks: Mapping[str, Mapping],
              missing_slots: Iterable[str]) -> dict[str, object]:
    joined, included = statuses["joined"], report["sample"]["results"]
    eligible = sum(statuses[status] for status in COVERED)
    reasons = [f"control-failed:{name}" for name, check in checks.items() if not check["passed"]]
    reasons += [f"missing-slots:{harness}" for harness in missing_slots]
    short = []
    if included < MIN_INCLUDED:
        short.append(f"sample:{included}<{MIN_INCLUDED}")
    if included < MIN_COVERAGE * eligible:
        short.append(f"coverage:{included}/{eligible}")
    if short and joined > included:
        short.append(f"no-result:{joined - included}")
    if reasons := reasons + short:
        return {"decision": "withheld", "reasons": reasons}
    scenarios = [(wait, report[f"{wait}m"]) for wait in WAITS]
    for wait, bounds in scenarios:
        if bounds["lower"]["recovered_seconds"] > 0 and bounds["upper"]["delayed_findings"] == 0:
            return {"decision": "warranted", "reasons": [], "wait_minutes": wait, "reviews": joined,
                    "recovered_minutes_per_review": {
                        bound: bounds[bound]["recovered_seconds"] / 60 / joined for bound in BOUNDS}}
    if any(bounds["lower"]["recovered_seconds"] > 0 for _, bounds in scenarios):
        return {"decision": "not-warranted", "reasons": ["delayed-findings"]}
    if any(bounds["upper"]["recovered_seconds"] > 0 for _, bounds in scenarios):
        return {"decision": "withheld", "reasons": ["unknown-time"]}
    return {"decision": "not-warranted", "reasons": ["no-qa-only-time"]}


def _approvals(connection: sqlite3.Connection, project: str, stop: float) -> dict[str, list[float]]:
    approvals: dict[str, list[float]] = defaultdict(list)
    for work, at in _rows(connection, """
            SELECT v.ticket_id, epoch(v.posted_at) FROM verdict_heads v
            LEFT JOIN handled_comments c USING (repo, ticket_id, comment_id)
            WHERE lower(v.repo) = ? AND upper(v.verdict) = 'APPROVE' AND epoch(v.posted_at) < ?
              AND coalesce(c.outcome, '') NOT LIKE 'stale-%' AND coalesce(c.outcome, '') NOT LIKE 'duplicate-%'""",
            project, stop):
        approvals[work].append(at)
    return approvals


def collect(db: Path, project: str, since: str | None = None, until: str | None = None,
            slots: Mapping[str, int] | None = None) -> dict:
    window = eval_report.metric_window(since, until)
    slug = types.repo_slug(project).lower()
    stop = window.until if window.until is not None else math.inf
    slots = slots or {}
    if any(type(n) is not int or n < 0 for n in slots.values()):
        raise EvalQaFixWaitError("slots must be non-negative integers")
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        reviews = join(connection, slug, window.since, window.until)
        workers = _workers(connection, stop)
        blockers = _blockers(connection, slug, stop)
        approvals = _approvals(connection, slug, stop)
    by_work: dict[str, list[Interval]] = defaultdict(list)
    rows, cases = [], []
    for review in reviews:
        recipient = review.fix_jobs[0].recipient if review.fix_jobs else ""
        busy = workers.get(recipient, [])
        blocked = [span for head, span in blockers[review.work] if head is None or _same(head, review.head)]
        spans = partition(review, busy, blocked, slots.get(recipient), stop)
        by_work[review.work].extend(spans)
        held = times = None
        if review.status == "joined":
            held = _held(review, approvals[review.work])
            times = dispatches(review, busy, blocked, slots.get(recipient), stop, held)
        cases.append((review, times, held))
        rows.append({**asdict(review), "partition": _seconds([spans]), "held": held, "dispatch": times})
    tally, report, checks = counts(reviews), what_if(cases), controls()
    missing = sorted({review.fix_jobs[0].recipient for review in reviews if review.status == "joined"} - set(slots))
    return {"project": slug, "since": since, "until": until, "counts": tally,
            "partition": _seconds(by_work.values()), "what_if": report, "controls": checks,
            "recommendation": recommend(tally["statuses"], report, checks, missing), "reviews": rows}
