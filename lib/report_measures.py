import sqlite3
from typing import NamedTuple

from lib import epoch
from lib.dispatch.types import CHECK_FAILED
from lib.eval_report import NoRatio, percentile

APPROVER_STATES = frozenset({"waiting-max", "awaiting-ok", "capped", "blocked"})
WINDOWS = (("last_7_days", 7 * 86400), ("last_28_days", 28 * 86400))
UNKNOWN = "unknown"

Key = tuple[str, str]


class CiJob(NamedTuple):
    key: Key
    run_id: str | None
    queued: float | None
    started: float | None
    completed: float | None
    failed: bool
    placed: tuple[float | None, ...]


_APPROVER_SQL = ", ".join(f"'{state}'" for state in sorted(APPROVER_STATES))


def measures(connection: sqlite3.Connection, now: float) -> dict[str, object]:
    epoch.register(connection)
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    moves = _moves(connection, tables)
    ended = {key: _ended(rows) for key, rows in moves.items()}
    open_since = {key: rows[-1][1] for key, rows in moves.items() if rows[-1][0] in APPROVER_STATES}
    handled = _handled(connection, tables)
    wait: dict[str, object] = {
        name: _window(ended, handled, now - span, now) for name, span in WINDOWS
    }
    wait["waiting_now"] = _waiting_now(_waiting(connection, tables), moves, open_since, now)
    jobs = _ci_jobs(connection, tables)
    ci = {name: _ci_window(jobs, set(moves), now - span, now) for name, span in WINDOWS}
    return {"wait_on_approver": wait, "ci": ci}


def _moves(connection: sqlite3.Connection, tables: set[str]) -> dict[Key, list[tuple[str, float]]]:
    moves: dict[Key, list[tuple[str, float]]] = {}
    if "ticket_transitions" not in tables:
        return moves
    for repo, ticket_id, to_state, at in connection.execute(
        "SELECT lower(repo), ticket_id, to_state, epoch(at) AS instant FROM ticket_transitions "
        "WHERE instant IS NOT NULL ORDER BY instant, id"
    ):
        moves.setdefault((repo, str(ticket_id)), []).append((to_state, at))
    return moves


def _ended(rows: list[tuple[str, float]]) -> list[tuple[float, float]]:
    return [
        (following[1] - at, following[1])
        for (state, at), following in zip(rows, rows[1:])
        if state in APPROVER_STATES
    ]


def _handled(connection: sqlite3.Connection, tables: set[str]) -> list[tuple[Key, float]]:
    if "handled_times" not in tables:
        return []
    return [
        ((repo, str(ticket_id)), at)
        for repo, ticket_id, at in connection.execute(
            "SELECT lower(repo), ticket_id, epoch(handled_at) AS instant FROM handled_times "
            "WHERE instant IS NOT NULL"
        )
    ]


def _waiting(connection: sqlite3.Connection, tables: set[str]) -> list[Key]:
    if not {"tracked_tickets", "ticket_state"} <= tables:
        return []
    return [
        (repo, str(ticket_id))
        for repo, ticket_id in connection.execute(
            f"""
            SELECT lower(tracked.repo), tracked.ticket_id
            FROM tracked_tickets AS tracked
            JOIN ticket_state AS state
              ON state.repo = tracked.repo AND state.ticket_id = tracked.ticket_id
            WHERE state.workflow_state IN ({_APPROVER_SQL})
            """
        )
    ]


def _window(
    ended: dict[Key, list[tuple[float, float]]],
    handled: list[tuple[Key, float]],
    since: float,
    now: float,
) -> dict[str, object]:
    sums: dict[Key, float] = {}
    for key, episodes in ended.items():
        for seconds, ended_at in episodes:
            if since <= ended_at <= now:
                sums[key] = sums.get(key, 0.0) + seconds
    untimed = {key for key, at in handled if key not in ended and since <= at <= now}
    values = list(sums.values())
    return {
        "since": since,
        "tickets": len(sums),
        "p50_seconds": _seconds(percentile(values, 0.5)),
        "p90_seconds": _seconds(percentile(values, 0.9)),
        "excluded": len(untimed),
    }


def _ci_jobs(connection: sqlite3.Connection, tables: set[str]) -> list[CiJob]:
    if "ci_job_history" not in tables:
        return []
    jobs = []
    for repo, ticket_id, run_id, queued, started, completed, conclusion, seen in connection.execute(
        "SELECT lower(repo), ticket_id, run_id, epoch(queued_at), epoch(started_at), "
        "epoch(completed_at), conclusion, epoch(seen_at) FROM ci_job_history"
    ):
        placed = tuple(at for at in (queued, started, completed) if at is not None) or (seen,)
        failed = conclusion in CHECK_FAILED
        jobs.append(CiJob((repo, str(ticket_id)), run_id, queued, started, completed, failed, placed))
    return jobs


def _ci_window(jobs: list[CiJob], timed: set[Key], since: float, now: float) -> dict[str, object]:
    def within(at: float | None) -> bool:
        return at is not None and since <= at <= now

    seen = [job for job in jobs if any(within(at) for at in job.placed)]
    counted = [job for job in seen if job.key in timed]
    waits = [job.started - job.queued for job in counted if job.queued is not None and within(job.started)]
    red = {
        (job.key[0], job.run_id)
        for job in counted
        if job.failed and job.run_id is not None and within(job.completed)
    }
    return {
        "since": since,
        "runner_waits": len(waits) if seen else UNKNOWN,
        "runner_wait_p50_seconds": _seconds(percentile(waits, 0.5)),
        "runner_wait_p90_seconds": _seconds(percentile(waits, 0.9)),
        "red_runs": len(red) if seen else UNKNOWN,
        "excluded": len({job.key for job in seen if job.key not in timed}),
    }


def _waiting_now(
    waiting: list[Key],
    moves: dict[Key, list[tuple[str, float]]],
    open_since: dict[Key, float],
    now: float,
) -> dict[str, object]:
    starts = [open_since[key] for key in waiting if key in open_since]
    return {
        "count": len(waiting),
        "oldest_seconds": round(now - min(starts)) if starts else UNKNOWN,
        "excluded": sum(1 for key in waiting if key not in moves),
    }


def _seconds(value: float | NoRatio) -> int | str:
    return UNKNOWN if isinstance(value, NoRatio) else round(value)
