import sqlite3
from bisect import bisect_left
from typing import NamedTuple

from lib import epoch, post_ship
from lib.dispatch.types import CHECK_FAILED
from lib.eval_report import NoRatio, percentile, shipped
from lib.telemetry import owner_job

APPROVER_STATES = frozenset({"waiting-max", "awaiting-ok", "capped", "blocked"})
WINDOWS = (("last_7_days", 7 * 86400), ("last_28_days", 28 * 86400))
UNKNOWN = "unknown"

Key = tuple[str, str]
Schema = dict[str, set[str]]


class CiJob(NamedTuple):
    key: Key
    run_id: str | None
    queued: float | None
    started: float | None
    completed: float | None
    failed: bool
    placed: tuple[float | None, ...]


_APPROVER_SQL = ", ".join(f"'{state}'" for state in sorted(APPROVER_STATES))
_TABLES = (
    "ticket_transitions",
    "handled_times",
    "tracked_tickets",
    "ticket_state",
    "jobs",
    "job_telemetry",
    "ci_job_history",
    "feeder_items",
    "feeder_main_fix",
    "shipped_outcomes",
    "deploy_events",
)


def measures(
    connection: sqlite3.Connection, now: float, *, total_slots: int | None = None
) -> dict[str, object]:
    epoch.register(connection)
    schema = _schema(connection)
    moves = _moves(connection, schema)
    ended = {key: _ended(rows) for key, rows in moves.items()}
    open_since = {key: rows[-1][1] for key, rows in moves.items() if rows[-1][0] in APPROVER_STATES}
    handled = _handled(connection, schema)
    wait: dict[str, object] = {
        name: _window(ended, handled, now - span, now) for name, span in WINDOWS
    }
    wait["waiting_now"] = _waiting_now(_waiting(connection, schema), moves, open_since, now)
    shipped_spans = _shipped_spans(moves)
    working = _working(connection, schema)
    shipped_states = _shipped_states(connection, schema)
    untimed = [(key, at) for key, at in handled if key not in moves and key in shipped_states]
    flow: dict[str, object] = {
        name: _flow_window(shipped_spans, working, untimed, now - span, now)
        for name, span in WINDOWS
    }
    jobs = _ci_jobs(connection, schema)
    ci = {name: _ci_window(jobs, set(moves), now - span, now) for name, span in WINDOWS}
    outcomes = post_ship.outcomes(
        connection, schema, {key: ship_at for key, (ship_at, _) in shipped_spans.items()}
    )
    shipped_hold = {
        name: post_ship.hold_window(outcomes, untimed, now - span, now) for name, span in WINDOWS
    }
    timed = _capacity_rows(connection, schema, now)
    capacity = {
        name: _capacity_window(timed, now - span, now, total_slots) for name, span in WINDOWS
    }
    deploy_times = _deploy_times(connection, schema, now)
    landing_to_prod = {
        name: _landing_window(shipped_spans, deploy_times, now - span, now) for name, span in WINDOWS
    }
    return {
        "wait_on_approver": wait,
        "flow": flow,
        "ci": ci,
        "shipped_hold": shipped_hold,
        "capacity": capacity,
        "landing_to_prod": landing_to_prod,
    }


def _schema(connection: sqlite3.Connection) -> Schema:
    present = {
        str(row[0]).lower()
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    return {
        table: {str(row[1]).lower() for row in connection.execute(f"PRAGMA table_info({table})")}
        for table in _TABLES
        if table in present
    }


def _has(schema: Schema, **required: set[str]) -> bool:
    return all(columns <= schema.get(table, set()) for table, columns in required.items())


def _moves(connection: sqlite3.Connection, schema: Schema) -> dict[Key, list[tuple[str, float]]]:
    moves: dict[Key, list[tuple[str, float]]] = {}
    if not _has(schema, ticket_transitions={"repo", "ticket_id", "to_state", "at", "id"}):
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


def _handled(connection: sqlite3.Connection, schema: Schema) -> list[tuple[Key, float]]:
    if not _has(schema, handled_times={"repo", "ticket_id", "handled_at"}):
        return []
    return [
        ((repo, str(ticket_id)), at)
        for repo, ticket_id, at in connection.execute(
            "SELECT lower(repo), ticket_id, epoch(handled_at) AS instant FROM handled_times "
            "WHERE instant IS NOT NULL"
        )
    ]


def _waiting(connection: sqlite3.Connection, schema: Schema) -> list[Key]:
    if not _has(
        schema,
        tracked_tickets={"repo", "ticket_id"},
        ticket_state={"repo", "ticket_id", "workflow_state"},
    ):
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


def _ci_jobs(connection: sqlite3.Connection, schema: Schema) -> list[CiJob]:
    if not _has(
        schema,
        ci_job_history={
            "repo",
            "ticket_id",
            "run_id",
            "queued_at",
            "started_at",
            "completed_at",
            "conclusion",
            "seen_at",
        },
    ):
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


def _share(value: float | NoRatio) -> float | str:
    return UNKNOWN if isinstance(value, NoRatio) else round(value, 4)


def _shipped_spans(moves: dict[Key, list[tuple[str, float]]]) -> dict[Key, tuple[float, float]]:
    spans: dict[Key, tuple[float, float]] = {}
    for key, rows in moves.items():
        ship_at = next((at for state, at in rows if shipped(key[0], state)), None)
        if ship_at is not None:
            spans[key] = (ship_at, ship_at - rows[0][1])
    return spans


def _working(connection: sqlite3.Connection, schema: Schema) -> dict[Key, float]:
    if not _has(
        schema,
        jobs={"id", "repo", "ticket_id"},
        job_telemetry={"job_id", "elapsed_seconds"},
    ):
        return {}
    return {
        (repo, str(ticket_id)): float(seconds)
        for repo, ticket_id, seconds in connection.execute(
            f"""
            SELECT lower(j.repo), j.ticket_id, SUM(t.elapsed_seconds)
            FROM jobs AS j
            JOIN job_telemetry AS t ON {owner_job(schema["job_telemetry"], "t")} = j.id
            WHERE t.elapsed_seconds IS NOT NULL
            GROUP BY lower(j.repo), j.ticket_id
            """
        )
    }


def _capacity_rows(connection: sqlite3.Connection, schema: Schema, now: float) -> list[tuple[float, float]]:
    if not _has(schema, job_telemetry={"finished_at", "elapsed_seconds"}):
        return []
    query = (
        "SELECT epoch(finished_at) AS finished, elapsed_seconds FROM job_telemetry "
        "WHERE finished BETWEEN ? AND ? AND typeof(elapsed_seconds) IN ('integer', 'real')"
    )
    if "parent_job_id" in schema["job_telemetry"]:
        query += " AND parent_job_id IS NULL"
    since = now - max(span for _, span in WINDOWS)
    return connection.execute(query, (since, now)).fetchall()


def _capacity_window(
    timed: list[tuple[float, float]], since: float, now: float, total_slots: int | None
) -> dict[str, object]:
    elapsed = [seconds for finished, seconds in timed if since <= finished <= now]
    used = sum(elapsed)
    available = max(0, total_slots or 0) * (now - since)
    return {
        "since": since,
        "busy_share": _share(min(1.0, max(0.0, used / available))) if available and elapsed else UNKNOWN,
        "slot_hours_used": round(used / 3600, 1),
        "slot_hours_available": round(available / 3600, 1) if available else UNKNOWN,
        "jobs_timed": len(elapsed),
    }


def _deploy_times(connection: sqlite3.Connection, schema: Schema, now: float) -> dict[str, list[float]]:
    times: dict[str, list[float]] = {}
    if not _has(schema, deploy_events={"repo", "deployed_at"}):
        return times
    for repo, at in connection.execute(
        "SELECT lower(repo), epoch(deployed_at) AS instant FROM deploy_events "
        "WHERE instant <= ? ORDER BY instant",
        (now,),
    ):
        times.setdefault(repo, []).append(at)
    return times


def _landing_window(
    shipped_spans: dict[Key, tuple[float, float]],
    deploy_times: dict[str, list[float]],
    since: float,
    now: float,
) -> dict[str, object]:
    latencies: list[float] = []
    excluded = 0
    for (repo, _), (ship_at, _) in shipped_spans.items():
        times = deploy_times.get(repo)
        if not times or not since <= ship_at <= now:
            continue
        index = bisect_left(times, ship_at)
        if ship_at < times[0] or index == len(times):
            excluded += 1
        else:
            latencies.append(times[index] - ship_at)
    return {
        "since": since,
        "deploys": len(latencies),
        "p50_seconds": _seconds(percentile(latencies, 0.5)),
        "p90_seconds": _seconds(percentile(latencies, 0.9)),
        "excluded": excluded,
    }


def _shipped_states(connection: sqlite3.Connection, schema: Schema) -> set[Key]:
    if not _has(schema, ticket_state={"repo", "ticket_id", "workflow_state"}):
        return set()
    return {
        (repo, str(ticket_id))
        for repo, ticket_id, state in connection.execute(
            "SELECT lower(repo), ticket_id, workflow_state FROM ticket_state "
            "WHERE workflow_state IS NOT NULL"
        )
        if shipped(repo, state)
    }


def _flow_window(
    shipped_spans: dict[Key, tuple[float, float]],
    working: dict[Key, float],
    untimed: list[tuple[Key, float]],
    since: float,
    now: float,
) -> dict[str, object]:
    shares: list[float] = []
    unmeasured = 0
    for key, (ship_at, total) in shipped_spans.items():
        if not (since <= ship_at <= now):
            continue
        if key not in working or total <= 0:
            unmeasured += 1
        else:
            shares.append(working[key] / total)
    return {
        "since": since,
        "tickets": len(shares),
        "working_share_p50": _share(percentile(shares, 0.5)),
        "excluded": len({key for key, at in untimed if since <= at <= now}),
        "unmeasured": unmeasured,
    }
