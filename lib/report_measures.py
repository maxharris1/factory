import sqlite3
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from typing import NamedTuple

from lib import epoch, job_detail, post_ship
from lib.dispatch.constants import TERMINAL_STATES
from lib.dispatch.helpers import _ticket_block
from lib.dispatch.types import CHECK_FAILED
from lib.eval_report import MetricWindow, NoRatio, _scorecard_verdicts, percentile, shipped
from lib.followups import split_parent
from lib.telemetry import owner_job

APPROVER_STATES = frozenset({"waiting-max", "awaiting-ok", "capped", "blocked"})
WINDOWS = (("last_7_days", 7 * 86400), ("last_28_days", 28 * 86400))
UNKNOWN = "unknown"

Key = tuple[str, str]
Schema = dict[str, set[str]]
Moves = dict[Key, list[tuple[str, float]]]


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
    "ticket_sources",
    "jobs",
    "job_telemetry",
    "ci_job_history",
    "feeder_items",
    "feeder_split_unsettled",
    "feeder_main_fix",
    "shipped_outcomes",
    "deploy_events",
    "review_events",
    "verdict_heads",
)


def measures(
    connection: sqlite3.Connection,
    now: float,
    *,
    total_slots: int | None = None,
    reuse: Callable[[object, Callable[[], list[post_ship.Outcome]]], list[post_ship.Outcome]] | None = None,
) -> dict[str, object]:
    """`reuse` may answer the post-ship outcomes, most of the work here, from an earlier call with
    the same ships."""
    epoch.register(connection)
    schema = snapshot_schema(connection)
    moves = ticket_moves(connection, schema)
    ended = {key: _ended(rows) for key, rows in moves.items()}
    open_since = {key: rows[-1][1] for key, rows in moves.items() if rows[-1][0] in APPROVER_STATES}
    handled = _handled(connection, schema)
    wait: dict[str, object] = {
        name: _window(ended, handled, now - span, now) for name, span in WINDOWS
    }
    wait["waiting_now"] = _waiting_now(_waiting(connection, schema), moves, open_since, now)
    ships = ship_times(moves)
    shipped_spans = {key: (at, at - moves[key][0][1]) for key, at in ships.items()}
    working = _working(connection, schema)
    shipped_states = _shipped_states(connection, schema)
    untimed = [(key, at) for key, at in handled if key not in moves and key in shipped_states]
    flow: dict[str, object] = {
        name: _flow_window(shipped_spans, working, untimed, now - span, now)
        for name, span in WINDOWS
    }
    jobs = _ci_jobs(connection, schema)
    ci = {name: _ci_window(jobs, set(moves), now - span, now) for name, span in WINDOWS}

    def shipped() -> list[post_ship.Outcome]:
        return post_ship.outcomes(connection, schema, ships)

    outcomes = shipped() if reuse is None else reuse(ships, shipped)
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


def snapshot_schema(connection: sqlite3.Connection) -> Schema:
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


def ticket_moves(connection: sqlite3.Connection, schema: Schema) -> Moves:
    moves: Moves = {}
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
    moves: Moves,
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


def ship_times(moves: Moves) -> dict[Key, float]:
    times = {}
    for key, rows in moves.items():
        ship_at = next((at for state, at in rows if shipped(key[0], state)), None)
        if ship_at is not None:
            times[key] = ship_at
    return times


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


WORK_MEASURES = ("rounds", "retries", "active_seconds", "queue_seconds")
ADMINISTRATIVE = frozenset({"split-parent", "abandoned"})
_NON_DELIVERY_STATES = frozenset({"abandoned", "refused"})


class _Attempt(NamedTuple):
    key: Key
    attempt: int | None
    created: float
    brief: str | None
    source: str | None


class _Outcome(NamedTuple):
    repo: str
    root: str
    keys: list[Key]


def merged_heads_at(
    connection: sqlite3.Connection, schema: Schema, moves: Moves, cutoff: float
) -> tuple[dict[Key, float], dict[Key, str]]:
    merged_at = {
        key: next(at for state, at in rows if state == "merged")
        for key, rows in moves.items()
        if any(state == "merged" for state, _ in rows)
    }
    heads = {
        key: head
        for key, head in post_ship.merged_heads(connection, schema).items()
        if key in merged_at and merged_at[key] <= cutoff
    }
    return merged_at, heads


def observed_through(connection: sqlite3.Connection, schema: Schema, cutoff: float) -> dict[str, float]:
    columns = schema.get("feeder_items", set())
    observed: dict[str, float] = {}
    for column in ("first_seen_at", "seen_at"):
        if {"repo", column} <= columns:
            for repo, at in connection.execute(
                f"SELECT lower(repo), max(epoch({column})) FROM feeder_items "
                f"WHERE epoch({column}) <= ? GROUP BY lower(repo)",
                (cutoff,),
            ):
                observed[repo] = max(at, observed.get(repo, at))
    return observed


def _release_escapes(
    connection: sqlite3.Connection, schema: Schema, moves: Moves, ships: dict[Key, float], window: MetricWindow
) -> dict[Key, bool]:
    cutoff = window.until if window.until is not None else datetime.now(timezone.utc).timestamp()
    _, heads = merged_heads_at(connection, schema, moves, cutoff)
    observed = observed_through(connection, schema, cutoff)
    return {
        outcome.key: outcome.regressed
        for outcome in post_ship.outcomes(connection, schema, ships, heads=heads, until=cutoff)
        if outcome.regressed or (
            not outcome.undated and observed.get(outcome.key[0], float("-inf")) >= outcome.settled_at
        )
    }


def outcome_work(connection: sqlite3.Connection, window: MetricWindow = MetricWindow()) -> dict[str, list[dict]]:
    epoch.register(connection)
    schema = snapshot_schema(connection)
    moves = ticket_moves(connection, schema)
    ships = ship_times(moves)
    escapes = _release_escapes(connection, schema, moves, ships, window) if ships else {}
    states = {key: rows[-1][0] for key, rows in moves.items()} | _current_states(connection, schema)
    attempts = _attempts(connection, schema)
    feeder_issues, work_types, administrative, feeder_split_parents = _feeder_issues(connection, schema)
    job_sources = {attempt.key: attempt.source for attempt in attempts.values() if attempt.source is not None}
    issues = job_sources | _ticket_sources(connection, schema) | feeder_issues
    unsettled = _unsettled_splits(connection, schema)
    parents = {
        (attempt.key[0], issue): str(parent)
        for attempt in attempts.values()
        if attempt.brief is not None
        and (parent := split_parent(_ticket_block(attempt.brief) or "")) is not None
        and (issue := issues.get(attempt.key, attempt.key[1])) != str(parent)
    }
    split_parents = feeder_split_parents | {(repo, parent) for (repo, _), parent in parents.items()}
    outcomes: dict[str, _Outcome] = {}
    for key in sorted({*moves, *states, *(attempt.key for attempt in attempts.values())}):
        repo, root = key[0], issues.get(key, key[1])
        seen = {root}
        while (repo, root) in parents and parents[(repo, root)] not in seen:
            root = parents[(repo, root)]
            seen.add(root)
        outcomes.setdefault(f"{repo}#{root}", _Outcome(repo, root, [])).keys.append(key)
    tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    verdicts = _scorecard_verdicts(connection, tables)
    verdicts_recorded = _has(schema, verdict_heads={"repo", "ticket_id", "comment_id"})
    retries_recorded = _has(schema, jobs={"attempt"})
    spent = _spent(connection, schema)
    by_ticket: dict[Key, list[tuple[str, _Attempt]]] = {}
    for job_id, attempt in attempts.items():
        by_ticket.setdefault(attempt.key, []).append((job_id, attempt))
    rows = []
    for name, outcome in sorted(outcomes.items()):
        jobs = [job for key in outcome.keys for job in by_ticket.get(key, [])]
        by_issue: dict[Key, list[Key]] = {}
        for key in outcome.keys:
            by_issue.setdefault((outcome.repo, issues.get(key, key[1])), []).append(key)
        open_keys = [
            key
            for key in outcome.keys
            if key not in ships
            and not shipped(key[0], states.get(key, ""))
            and states.get(key) not in TERMINAL_STATES
            and not (states.get(key) is None and (outcome.repo, issues.get(key, key[1])) in split_parents)
        ]
        delivered_keys = {
            key
            for key in outcome.keys
            if key in ships and key not in administrative and states.get(key) not in _NON_DELIVERY_STATES
        }
        delivered = [ships[key] for key in delivered_keys]
        required_issues = [issue for issue in by_issue if issue not in split_parents]
        all_required_delivered = bool(required_issues) and all(
            any(key in delivered_keys for key in by_issue[issue]) for issue in required_issues
        )
        outcome_unsettled = any(issue in unsettled for issue in {(outcome.repo, outcome.root), *by_issue})
        if open_keys or outcome_unsettled or (delivered and not all_required_delivered):
            status = "incomplete"
        else:
            status = "delivered" if delivered else "abandoned"
        activity = [at for key in outcome.keys for _, at in moves.get(key, [])]
        last = max([*activity, *(attempt.created for _, attempt in jobs)], default=None)
        at = max(delivered) if status == "delivered" else last
        if not window.contains(at):
            continue
        escaped = cycle_hours = None
        if status == "delivered":
            cycle_hours = (at - min(activity)) / 3600
            if any(escapes.get(key) for key in delivered_keys):
                escaped = True
            elif delivered_keys <= escapes.keys():
                escaped = False
        decisions = sorted(
            (verdict for key in outcome.keys for verdict in verdicts.get(key, [])), key=lambda verdict: verdict.sequence
        )
        timed = [seconds for job_id, _ in jobs if (seconds := spent.get(job_id, (None, None))[0]) is not None]
        queued = [
            max(0.0, started - attempt.created)
            for job_id, attempt in jobs
            if (started := spent.get(job_id, (None, None))[1]) is not None
        ]
        rows.append(
            {
                "id": name,
                "at": at,
                "cycle_hours": cycle_hours,
                "escaped": escaped,
                "project": outcome.repo,
                "work_type": work_types.get((outcome.repo, outcome.root), UNKNOWN),
                "status": status,
                "tickets": [ticket for _, ticket in outcome.keys],
                "attempts": len(jobs),
                "first_decision": ("approve" if decisions[0].approved else "revise") if decisions else UNKNOWN,
                "rounds": _labelled(len(decisions), verdicts_recorded),
                "retries": _labelled(sum((attempt.attempt or 1) > 1 for _, attempt in jobs), retries_recorded),
                "active_seconds": _covered(timed, len(jobs)),
                "queue_seconds": _covered(queued, len(jobs)),
            }
        )
    return {"outcomes": rows, "groups": _groups(rows)}


def _labelled(value: int, recorded: bool) -> dict[str, object]:
    return {"value": round(value), "label": "measured"} if recorded else {"value": None, "label": "unavailable"}


def _covered(values: list[float], total: int) -> dict[str, object]:
    if not values:
        return {"value": None, "label": "unavailable"}
    return {"value": round(sum(values)), "label": "measured" if len(values) == total else "estimated"}


def _groups(rows: list[dict]) -> list[dict[str, object]]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        groups.setdefault((row["project"], row["work_type"]), []).append(row)
    found = []
    for (project, work_type), members in sorted(groups.items()):
        delivered = [row for row in members if row["status"] == "delivered"]
        attempts = sum(row["attempts"] for row in delivered)
        found.append(
            {
                "project": project,
                "work_type": work_type,
                "delivered": len(delivered),
                "incomplete": sum(row["status"] == "incomplete" for row in members),
                "abandoned": sum(row["status"] == "abandoned" for row in members),
                "attempts_per_outcome": round(attempts / len(delivered), 2) if delivered else None,
                "first_decision": dict(sorted(Counter(row["first_decision"] for row in delivered).items())),
                **{name: _spread([row[name] for row in delivered]) for name in WORK_MEASURES},
            }
        )
    return found


def _spread(values: list[dict]) -> dict[str, object]:
    measured = [value["value"] for value in values if value["label"] == "measured"]
    return {
        "measured": len(measured),
        "missing": len(values) - len(measured),
        "p50": _rounded(percentile(measured, 0.5)),
        "p90": _rounded(percentile(measured, 0.9)),
    }


def _rounded(value: float | NoRatio) -> float | None:
    return None if isinstance(value, NoRatio) else round(value, 2)


def _current_states(connection: sqlite3.Connection, schema: Schema) -> dict[Key, str]:
    if not _has(schema, ticket_state={"repo", "ticket_id", "workflow_state"}):
        return {}
    return {
        (repo, str(ticket_id)): state
        for repo, ticket_id, state in connection.execute(
            "SELECT lower(repo), ticket_id, workflow_state FROM ticket_state WHERE workflow_state IS NOT NULL"
        )
    }


def _source_issue(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    issue = value.strip().removeprefix("#")
    return issue or None


def _ticket_sources(connection: sqlite3.Connection, schema: Schema) -> dict[Key, str]:
    if not _has(schema, ticket_sources={"repo", "ticket_id", "source"}):
        return {}
    found: dict[Key, str] = {}
    for repo, ticket_id, source in connection.execute(
        "SELECT lower(repo), ticket_id, source FROM ticket_sources WHERE source IS NOT NULL"
    ):
        if (issue := _source_issue(source)) is not None:
            found[(repo, str(ticket_id))] = issue
    return found


def _attempts(connection: sqlite3.Connection, schema: Schema) -> dict[str, _Attempt]:
    if not _has(schema, jobs={"id", "repo", "ticket_id", "action", "state", "created_at", "detail"}):
        return {}
    attempt = "attempt" if "attempt" in schema["jobs"] else "NULL"
    found = {}
    for job_id, repo, ticket_id, action, number, created, detail in connection.execute(
        f"SELECT id, lower(repo), ticket_id, action, {attempt}, epoch(created_at), detail FROM jobs "
        "ORDER BY created_at, id"
    ):
        raw = job_detail.load_row(connection, job_id, detail) if action in ("plan", "build") else detail
        data = job_detail.as_object(raw)
        brief = data.get("brief_text") if data and action in ("plan", "build") else None
        source = _source_issue(data.get("source_issue")) if data else None
        found[str(job_id)] = _Attempt(
            (repo, str(ticket_id)), number, created, brief if isinstance(brief, str) else None, source
        )
    return found


def _feeder_issues(
    connection: sqlite3.Connection, schema: Schema
) -> tuple[dict[Key, str], dict[Key, str], set[Key], set[Key]]:
    if not _has(schema, feeder_items={"repo", "issue", "ticket_id", "bug"}):
        return {}, {}, set(), set()
    state = "state" if "state" in schema["feeder_items"] else "NULL"
    issues: dict[Key, str] = {}
    work_types: dict[Key, str] = {}
    administrative: set[Key] = set()
    split_parents: set[Key] = set()
    for repo, issue, ticket_id, bug, item_state in connection.execute(
        f"SELECT lower(repo), issue, ticket_id, bug, {state} FROM feeder_items"
    ):
        issue_key = (repo, str(issue))
        work_types[issue_key] = "bug-fix" if bug else "feature"
        if item_state == "split-parent":
            split_parents.add(issue_key)
        if ticket_id is not None:
            issues[(repo, str(ticket_id))] = str(issue)
            if item_state in ADMINISTRATIVE:
                administrative.add((repo, str(ticket_id)))
    return issues, work_types, administrative, split_parents


def _unsettled_splits(connection: sqlite3.Connection, schema: Schema) -> set[Key]:
    if not _has(schema, feeder_split_unsettled={"repo", "parent"}):
        return set()
    return {
        (repo, str(parent))
        for repo, parent in connection.execute("SELECT lower(repo), parent FROM feeder_split_unsettled")
    }


def _spent(connection: sqlite3.Connection, schema: Schema) -> dict[str, tuple[float | None, float | None]]:
    if not _has(schema, job_telemetry={"job_id", "elapsed_seconds", "started_at"}):
        return {}
    owner = owner_job(schema["job_telemetry"], "t")
    return {
        str(job_id): (seconds, started)
        for job_id, seconds, started in connection.execute(
            f"SELECT {owner} AS owner, SUM(t.elapsed_seconds), MIN(epoch(t.started_at)) "
            "FROM job_telemetry AS t GROUP BY owner"
        )
    }
