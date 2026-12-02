from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from lib import epoch, exposure, job_detail, pricing
from lib.role_router import Sample, parse_sample, routed_slot

Role = Literal["plan", "build", "review"]
Mark = Literal["sampled", "default"]
Ticket = tuple[str, str]
MixVersion = int | Literal["defaults"]

ROLE_ORDER: tuple[Role, ...] = ("plan", "build", "review")
_ROLES: dict[str, Role] = {"plan": "plan", "build": "build", "fix": "build", "review": "review"}
APPROVE, REVISE, BLOCKED = "APPROVE", "REVISE", "BLOCKED"
_DETAIL_KEYS = ("kind", "risk", "routing")
_DETAIL = (
    "CASE WHEN json_valid(detail) THEN json_object("
    + ", ".join(f"'{key}', json_extract(detail, '$.{key}')" for key in (*_DETAIL_KEYS, job_detail.MARKER))
    + ") END"
)


@dataclass(frozen=True)
class Measure:
    value: float | None
    of: int


@dataclass(frozen=True)
class VerdictMix:
    approve: int
    revise: int
    blocked: int
    of: int


@dataclass(frozen=True)
class Row:
    role: Role
    harness: str
    model: str | None
    risk: str | None
    plan_first: bool
    mark: Mark
    tickets: int
    jobs: int
    share: Measure
    rounds_to_approve: Measure
    verdicts: VerdictMix | None
    fix_rounds: Measure
    first_push_ci: Measure
    changed_lines: Measure
    elapsed_minutes: Measure
    tokens_in: Measure
    tokens_cached: Measure
    tokens_out: Measure
    cost_usd: Measure
    cost_estimated: bool
    cost_unknown_jobs: int
    members: frozenset[Ticket] = field(default=frozenset(), compare=False, repr=False)


@dataclass(frozen=True)
class Window:
    since: float | None = None
    mix: MixVersion | None = None


@dataclass(frozen=True)
class _Job:
    id: str
    ticket: Ticket
    action: str
    recipient: str
    created_at: float | None
    comment: str | None
    detail: dict


@dataclass(frozen=True)
class _Verdict:
    comment: str
    verdict: str | None
    changed_lines: int | None


@dataclass(frozen=True)
class _Telemetry:
    elapsed_minutes: float | None
    tokens: tuple[int, int, int] | None
    cost_usd: float | None
    cost_estimated: bool


def rows(db: Path, *, since: float | None = None, repo: str | None = None) -> list[Row]:
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        connection.execute("PRAGMA query_only = ON")
        return windowed(connection, [Window(since)], repo=repo)[0]


def windowed(
    connection: sqlite3.Connection, windows: Sequence[Window], *, repo: str | None = None
) -> list[list[Row]]:
    epoch.register(connection)
    tables = {
        name
        for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if "jobs" not in tables:
        return [[] for _ in windows]
    on_repo, params = ("WHERE lower(repo) = lower(?)", (repo,)) if repo is not None else ("", ())
    ran = f"{on_repo or 'WHERE 1'} AND state IN ('done', 'failed')"
    jobs = [
        _Job(
            job_id,
            (job_repo.lower(), ticket_id),
            action,
            recipient,
            created_at,
            None if comment is None else str(comment),
            _detail(connection, job_id, detail),
        )
        for job_id, job_repo, ticket_id, action, recipient, detail, created_at, comment
        in connection.execute(
            f"SELECT id, repo, ticket_id, action, recipient, {_DETAIL}, {epoch.sql('created_at')}, "
            f"handoff_comment_id FROM jobs {ran} "
            f"ORDER BY {epoch.sql('created_at')} IS NULL, {epoch.sql('created_at')}, rowid",
            params,
        )
    ]
    models: dict[str, str] = {}
    if exposure.TABLE in tables:
        models = dict(
            connection.execute(
                f"SELECT job_id, model FROM {exposure.TABLE} "
                f"WHERE job_id IN (SELECT id FROM jobs {ran})",
                params,
            )
        )
    verdicts: dict[Ticket, list[_Verdict]] = defaultdict(list)
    if "verdict_heads" in tables:
        verdict, lines, posted = _columns(
            connection, "verdict_heads", "verdict", "changed_lines", "posted_at"
        )
        for head_repo, ticket_id, comment, value, changed in connection.execute(
            f"SELECT repo, ticket_id, comment_id, {verdict}, {lines} "
            f"FROM verdict_heads {on_repo} "
            f"ORDER BY {epoch.sql(posted)} IS NULL, {epoch.sql(posted)}, rowid",
            params,
        ):
            verdicts[(head_repo.lower(), ticket_id)].append(
                _Verdict(str(comment), value, changed)
            )
    first_ci: dict[Ticket, bool] = {}
    if "ci_events" in tables:
        for ci_repo, ticket_id, status in connection.execute(
            f"SELECT repo, ticket_id, status FROM ci_events {on_repo} ORDER BY rowid", params
        ):
            first_ci.setdefault((ci_repo.lower(), ticket_id), status == "success")
    telemetry: dict[str, _Telemetry] = {}
    if "job_telemetry" in tables:
        names = _columns(
            connection, "job_telemetry", "job_id", "harness", "elapsed_seconds",
            "tokens_in", "tokens_cached", "tokens_out", "cost_usd", "tokens_unknown",
        )
        recipients = {job.id: job.recipient for job in jobs}
        for job_id, harness, elapsed, *tokens, cost, unknown in connection.execute(
            f"SELECT {', '.join(names)} FROM job_telemetry "
            f"WHERE {names[0]} IN (SELECT id FROM jobs {ran})",
            params,
        ):
            telemetry[job_id] = _telemetry(
                harness or recipients[job_id], elapsed, tokens, cost, unknown
            )

    jobs = [job for job in jobs if job.detail.get("kind") != "merge-only"]
    planned = {job.ticket for job in jobs if job.action == "plan"}
    fixes = Counter(job.ticket for job in jobs if job.action == "fix")
    samples: dict[Ticket, Sample] = {}
    for job in jobs:
        sample = parse_sample(_routing(job).get("sample"))
        if sample is not None:
            samples[job.ticket] = sample
    rounds = {
        ticket: next(n for n, v in enumerate(heads, 1) if v.verdict == APPROVE)
        for ticket, heads in verdicts.items()
        if any(v.verdict == APPROVE for v in heads)
    }
    sizes = {
        ticket: next(v.changed_lines for v in heads if v.changed_lines is not None)
        for ticket, heads in verdicts.items()
        if any(v.changed_lines is not None for v in heads)
    }

    reports = []
    for window in windows:
        groups: dict[tuple, list[_Job]] = defaultdict(list)
        role_tickets: dict[Role, set[Ticket]] = defaultdict(set)
        for job in jobs:
            role = _ROLES.get(job.action)
            if role is None or not _in(window, job, role):
                continue
            key = (
                role,
                job.recipient,
                _model(job, models.get(job.id)),
                _risk(job),
                job.ticket in planned,
                _mark(job, role, samples.get(job.ticket)),
            )
            groups[key].append(job)
            role_tickets[role].add(job.ticket)

        report = []
        for key, members in groups.items():
            role = key[0]
            tickets = {job.ticket for job in members}
            if role == "review":
                own = {(job.ticket, job.comment) for job in members}
                counted = [
                    v.verdict for t in tickets for v in verdicts.get(t, ()) if (t, v.comment) in own
                ]
            else:
                counted = [v.verdict for t in tickets for v in verdicts.get(t, ())]
            everyone = len(role_tickets[role])
            runs = [telemetry[job.id] for job in members if job.id in telemetry]
            costs = [run.cost_usd for run in runs if run.cost_usd is not None]
            measured = [run.tokens for run in runs if run.tokens is not None]
            report.append(
                Row(
                    *key,
                    tickets=len(tickets),
                    jobs=len(members),
                    share=Measure(len(tickets) / everyone, everyone),
                    rounds_to_approve=_mean([rounds[t] for t in tickets if t in rounds]),
                    verdicts=_mix(counted),
                    fix_rounds=_mean([fixes[t] for t in tickets]),
                    first_push_ci=_mean([first_ci[t] for t in tickets if t in first_ci]),
                    changed_lines=_mean([sizes[t] for t in tickets if t in sizes]),
                    elapsed_minutes=_mean(
                        [run.elapsed_minutes for run in runs if run.elapsed_minutes is not None]
                    ),
                    tokens_in=_mean([tokens[0] for tokens in measured]),
                    tokens_cached=_mean([tokens[1] for tokens in measured]),
                    tokens_out=_mean([tokens[2] for tokens in measured]),
                    cost_usd=_mean(costs),
                    cost_estimated=any(run.cost_estimated for run in runs),
                    cost_unknown_jobs=len(members) - len(costs),
                    members=frozenset(tickets),
                )
            )
        reports.append(sorted(report, key=_order))
    return reports


def _has_fix(sample: object) -> bool:
    return isinstance(sample, dict) and isinstance(sample.get("fix"), dict)


def _in(window: Window, job: _Job, role: Role) -> bool:
    if window.since is not None and (job.created_at is None or job.created_at < window.since):
        return False
    if window.mix is None:
        return True
    sample = _routing(job).get("sample")
    side = "review" if role == "review" else "fix" if job.action == "fix" and _has_fix(sample) else "build"
    draw = sample.get(side) if isinstance(sample, dict) else None
    version = draw.get("shares_version") if isinstance(draw, dict) else None
    return type(version) is type(window.mix) and version == window.mix


def as_json(row: Row) -> dict:
    return {key: value for key, value in asdict(row).items() if key != "members"}


def _detail(connection: sqlite3.Connection, job_id: str, picked: str | None) -> dict:
    fields = job_detail.as_object(picked) or {}
    spilled = fields.pop(job_detail.MARKER, None)
    detail = {key: value for key, value in fields.items() if value is not None}
    names = [name for name in spilled if name in _DETAIL_KEYS] if isinstance(spilled, list) else []
    if not names:
        return detail
    try:
        loaded = job_detail.load_row(connection, job_id, json.dumps({**detail, job_detail.MARKER: names}))
        merged = json.loads(loaded) if loaded is not None else None
    except ValueError:
        return {}
    return merged if isinstance(merged, dict) else {}


def _routing(job: _Job) -> dict:
    routing = job.detail.get("routing")
    return routing if isinstance(routing, dict) else {}


def _model(job: _Job, reported: str | None) -> str | None:
    if reported is not None and reported != exposure.UNKNOWN:
        return reported
    routed, _ = routed_slot(_routing(job), action=job.action, harness=job.recipient)
    return routed if isinstance(routed, str) else None


def _risk(job: _Job) -> str | None:
    risk = job.detail.get("risk")
    return risk if isinstance(risk, str) else None


def _mark(job: _Job, role: Role, sample: Sample | None) -> Mark:
    if sample is None:
        return "default"
    # A fix follows its own draw. The build draw stands in only when no fix draw was taken.
    draw = (
        sample.review
        if role == "review"
        else sample.fix if job.action == "fix" and sample.fix is not None else sample.build
    )
    sampled = draw is not None and draw.picked and job.recipient == draw.harness
    return "sampled" if sampled else "default"


def _columns(connection: sqlite3.Connection, table: str, *names: str) -> list[str]:
    present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    return [name if name in present else "NULL" for name in names]


def _telemetry(
    harness: str,
    elapsed_seconds: float | None,
    tokens: list[int | None],
    cost_usd: float | None,
    unknown: int | None,
) -> _Telemetry:
    tokens_in, tokens_cached, tokens_out = (count or 0 for count in tokens)
    known = any((tokens_in, tokens_cached, tokens_out)) if unknown is None else unknown == 0
    minutes = None if elapsed_seconds is None else elapsed_seconds / 60
    if not known:
        return _Telemetry(minutes, None, None, False)
    reported = pricing.reported_cost(cost_usd)
    if reported is not None:
        return _Telemetry(minutes, (tokens_in, tokens_cached, tokens_out), reported, False)
    estimate = pricing.estimate_cost_usd(
        harness, tokens_in=tokens_in, tokens_cached=tokens_cached, tokens_out=tokens_out
    )
    return _Telemetry(
        minutes, (tokens_in, tokens_cached, tokens_out), estimate, estimate is not None
    )


def _mean(values: list[float]) -> Measure:
    return Measure(sum(values) / len(values) if values else None, len(values))


def _mix(verdicts: list[str | None]) -> VerdictMix | None:
    counts = Counter(verdicts)
    known = counts[APPROVE] + counts[REVISE] + counts[BLOCKED]
    if known == 0:
        return None
    return VerdictMix(counts[APPROVE], counts[REVISE], counts[BLOCKED], known)


def _order(row: Row) -> tuple:
    def none_first(value: str | None) -> tuple[bool, str]:
        return (value is not None, value or "")

    return (
        ROLE_ORDER.index(row.role),
        row.harness,
        none_first(row.model),
        none_first(row.risk),
        row.plan_first,
        row.mark,
    )


def _text(value: object) -> str:
    return "-" if value is None else str(value)


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _measure(measure: Measure) -> str:
    return "-" if measure.value is None else f"{measure.value:.2f} ({measure.of})"


def _verdicts(mix: VerdictMix | None) -> str:
    return "-" if mix is None else f"A{mix.approve} R{mix.revise} B{mix.blocked}"


def _field(name: str, show: Callable[..., str] = _text) -> Callable[[Row], str]:
    return lambda row: show(getattr(row, name))


COLUMNS: tuple[tuple[str, Callable[[Row], str]], ...] = (
    ("role", _field("role")),
    ("harness", _field("harness")),
    ("model", _field("model")),
    ("risk", _field("risk")),
    ("plan-first", _field("plan_first", _yes_no)),
    ("mark", _field("mark")),
    ("tickets", _field("tickets")),
    ("jobs", _field("jobs")),
    ("share", _field("share", _measure)),
    ("rounds", _field("rounds_to_approve", _measure)),
    ("verdicts", _field("verdicts", _verdicts)),
    ("fix-rounds", _field("fix_rounds", _measure)),
    ("first-push-ci", _field("first_push_ci", _measure)),
    ("lines", _field("changed_lines", _measure)),
    ("minutes", _field("elapsed_minutes", _measure)),
    ("tokens-in", _field("tokens_in", _measure)),
    ("tokens-cached", _field("tokens_cached", _measure)),
    ("tokens-out", _field("tokens_out", _measure)),
    ("cost-usd", _field("cost_usd", _measure)),
)

FOOTER = (
    "first-push CI is approximate because it reads the first CI status the dispatcher "
    "recorded for each ticket, not necessarily the first push.\n"
    "- means unknown; (n) is the count measured."
)


def render(rows: list[Row]) -> str:
    table = [[header for header, _ in COLUMNS]]
    table += [[cell(row) for _, cell in COLUMNS] for row in rows]
    widths = [max(len(line[i]) for line in table) for i in range(len(COLUMNS))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip() for line in table]
    if not rows:
        lines.append("no jobs ran in this window")
    return "\n".join(lines) + "\n\n" + FOOTER
