from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Literal, NamedTuple

from lib.dashboard_evals import KEEP, METRIC_KEYS, ROLLUP_SCHEMA, UNRECORDED
from lib.dashboard_pages.common import _e, _num, duration
from lib.dashboard_static import read_asset
from lib.dashboard_telemetry import _compact, _usd
from lib.project_readiness import CHECKS

SHIPPED = ("merged", "done", "handed-off")
ROUND_BUCKETS = ("0 rounds", "1 round", "2 rounds", "3 rounds", "4 or more")
READINESS_STATES = {
    "ready": "Verified", "verified": "Verified", "missing": "Missing",
    "inapplicable": "Inapplicable", "failed": "Failed",
}


@dataclass(frozen=True)
class Kind:
    scale: float
    digits: int
    prefix: str = ""
    suffix: str = ""
    delta_suffix: str = ""


KINDS = {
    "count": Kind(1, 0),
    "rate": Kind(100, 0, suffix="%", delta_suffix=" pts"),
    "hours": Kind(1, 1, suffix=" h", delta_suffix=" h"),
    "usd": Kind(1, 2, prefix="$"),
}


@dataclass(frozen=True)
class EvalRow:
    label: str
    kind: str
    better: Literal["up", "down"]
    metric: str
    shipped: bool = False


EVAL_ROWS = (
    EvalRow("Throughput (tickets shipped)", "count", "up", "tickets-succeeded", shipped=True),
    EvalRow("First-pass approve rate (lifetime)", "rate", "up", "first-pass-approve-rate"),
    EvalRow("Cap rate (lifetime)", "rate", "down", "cap-rate"),
    EvalRow("Poll errors", "count", "down", "poll-errors"),
    EvalRow("Stuck jobs", "count", "down", "stuck-jobs"),
    EvalRow("Failed jobs", "count", "down", "failed-jobs"),
    EvalRow("Cycle time p50", "hours", "down", "cycle-time-p50-hours"),
    EvalRow("Cycle time p90", "hours", "down", "cycle-time-p90-hours"),
    EvalRow("Max interventions", "count", "down", "max-interventions"),
    EvalRow("Wasted wakes", "count", "down", "wasted-wakes"),
    EvalRow("Productive spend", "usd", "up", "productive-cost-usd"),
    EvalRow("Wasted spend", "usd", "down", "wasted-cost-usd"),
)


def _value(row: EvalRow, weeks: list[dict], i: int) -> float | None:
    def read(j: int) -> float | None:
        value = weeks[j]["metrics"].get(row.metric) if j < len(weeks) else None
        return None if isinstance(value, bool) or not isinstance(value, (int, float)) else float(value)

    now = read(i)
    if not row.shipped or now is None:
        return now
    before = read(i + 1)
    return None if before is None else now - before


def _half_up(value: float, digits: int) -> float | None:
    scaled = value * 10**digits
    if not math.isfinite(scaled):
        return None
    whole = math.floor(scaled)
    return (whole + 1 if scaled - whole >= 0.5 else whole) / 10**digits


def _format(kind: Kind, number: float, suffix: str, signed: bool) -> str:
    sign = "-" if number < 0 else "+" if signed and number > 0 else ""
    return f"{sign}{kind.prefix}{abs(number):,.{kind.digits}f}{suffix}"


def _tenths(value: int) -> str:
    return f"{value // 10}.{value % 10}"


TEXT = {
    "readiness": "Project readiness",
    "latest_assessment": "latest assessment",
    "no_assessment": "No assessment available.",
    "checks": "Readiness checks",
    "gaps": "Knowledge gaps",
    "not_assessed": "Not assessed",
    "unknown": "unknown",
    "no_week": "No weekly report yet.",
    "week_of": "week of ",
    "weeks": " weeks · ",
    "to": " to ",
    "stepped_in": "times Max stepped in",
    "first_review": "approved on the first review · lifetime",
    "median": "median intake to ship · ",
    "at_90th": " at the 90th",
    "no_add": "weekly medians do not add across weeks",
    "no_telemetry": "no telemetry",
    "no_reporter": "no harness reports cost",
    "no_spend": "spend not recorded",
    "rounds": "Rounds before a ticket ships",
    "shipped": " shipped tickets",
    "no_shipped": "no shipped tickets yet",
    "cap": "Reviews that hit their round cap · lifetime",
    "failed": "Failed jobs ",
    "stuck": "Stuck jobs ",
    "poll_errors": "Poll errors ",
    "lifetime": "Lifetime",
    "done": " jobs done · ",
    "failed_jobs": " failed · ",
    "of": "% of ",
    "finished": " finished",
    "no_finished": "no finished jobs yet",
    "hands": "Who hands work to whom",
    "share_def": "scripted / (scripted + grok wakes)",
    "no_share": "—",
    "by_script": "handed on by a script, no bot woken",
    "no_handoffs": "no handoffs yet",
    "scripted": "Scripted handoffs",
    "bot_to_bot": "Bot to bot, through a grok wake",
    "engine_handled": "Handled by the rule engine",
    "engine_escalated": "Escalated by the rule engine",
    "wakes": "Wakes that were wasted ",
    "tokens": "Where the tokens went",
    "tokens_sub_prefix": "last ",
    "tokens_sub_suffix": " days, as each harness reports it",
    "all": "all",
    "estimated": " estimated",
    "no_token_usage": " report no token usage",
    "models": "Model against model, on the same job",
    "models_note": "Each row counts only the jobs that model did on that role since the mix was saved, so two models are compared on like work.",
    "tracked_defaults": "tracked defaults",
    "no_mix_jobs": "No jobs under the current mix yet.",
    "shipped_per_day": "Shipped per day",
    "shipped_sub": " shipped · last two weeks",
    "two_weeks_ago": "two weeks ago",
    "now": "now",
    "last_day": " shipped in the last 24 hours",
    "between": " shipped between ",
    "and": " and ",
    "days_ago": " days ago",
    "measures": "Worth measuring next",
    "digest": "Weekly failure & overrule digest",
    "scorecard": "RSI model scorecard",
    "latest_report": "latest weekly report",
    "no_digest": "No weekly digest yet.",
    "no_scorecard": "No model scorecard yet.",
    "empty_scorecard": "No scored jobs in the latest weekly report.",
    "none_recorded": "none recorded",
    "failure_causes": "Failure causes",
    "conflict_files": "Conflict files",
    "decisions_overrules": "Decisions & overrules",
    "another_round": "Another round",
    "overrule": "Overrule",
    "split": "Split",
    "overruled_reasons": "Overruled reasons",
    "qa_by_runner": "QA by runner",
    "qa_legend": "passed / failed / blocked / cancelled · lanes, run hours, queue wait",
    "lanes": " lanes, ",
    "wait": " wait",
    "account_totals": "Account tokens & shadow spend",
    "outcomes": "Measured outcomes",
    "all_projects": "all projects",
    "unavailable": "unavailable",
    "no_window": "window not recorded",
    "from": "from ",
    "until": "until ",
    "against": " against ",
    "compared": "Compared windows",
    "sample": "Sample size",
    "assessment": "Assessment",
    "outcomes_n": " outcomes, ",
    "settled_n": " settled",
    "baseline_n": " · baseline ",
    "no_baseline_n": " outcomes · no baseline",
    "throughput_note": "Throughput above shows ",
    "comparison_note": ". This comparison always covers the latest weekly report's window.",
    "no_release": "No release scorecard yet.",
    "unsupported": "The latest weekly report has no release scorecard.",
    "invalid": "The latest weekly report's scorecard could not be read.",
    "no data": "No outcomes for this cohort in the latest weekly report.",
    "no baseline": "No baseline report to compare against.",
    "unsupported baseline": "The baseline report's scorecard is in an unsupported format.",
    "insufficient": "insufficient sample",
}
HARNESS_TINTS = frozenset({"claude", "codex", "cursor", "gemini", "grok"})
TOKEN_COLS = ("harness", "jobs", "tokens in", "cached", "tokens out", "cost")
MODEL_COLS = ("role", "harness", "model", "risk band", "share", "jobs", "rounds to approve", "fix rounds", "cost per job")
ACCOUNT_COLS = ("account", "jobs", "tokens in", "cached", "tokens out", "shadow USD")
SCORECARD_COLS = (
    "role", "harness", "model", "effort", "jobs", "tickets",
    "r1 approve", "avg rounds", "fail rate", "exit-0 fail", "avg tokens",
    "median time", "shadow $/ticket",
)
READABLE = ("ok", "no baseline", "unsupported baseline")
OUTCOME_COLS = ("measure", "current", "baseline", "change", "basis", "covered")
OUTCOME_KINDS = {**KINDS, "rounds": Kind(1, 1)}
OUTCOME_ROWS = (
    ("Verified delivery", "verified_delivery", "value", "verified_delivery", "rate"),
    ("Approved on first review", "first_review_approve", "value", "first_review_approve", "rate"),
    ("Escaped defects", "escape_rate", "value", "escape_rate", "rate"),
    ("Escalations, change per delivery", "escalations", "value", "escalations", "rounds"),
    ("Review rounds", "rounds", "value", "rounds", "rounds"),
    ("Review rounds, 90th", "rounds", "p90", "rounds_p90", "rounds"),
    ("Cycle time", "cycle_hours", "value", "cycle_hours", "hours"),
    ("Cycle time, 90th", "cycle_hours", "p90", "cycle_hours_p90", "hours"),
    ("Tokens, measured, change per delivery", "tokens_measured", "value", "tokens_measured", "count"),
    ("Tokens, estimated, change per delivery", "tokens_estimated", "value", "tokens_estimated", "count"),
    ("Cost, measured, change per delivery", "cost_usd_measured", "value", "cost_usd_measured", "usd"),
    ("Cost, estimated, change per delivery", "cost_usd_estimated", "value", "cost_usd_estimated", "usd"),
)
_ROWS = {row.metric: row for row in EVAL_ROWS}


class Window(NamedTuple):
    key: str
    label: str
    weeks: int | None
    per: str
    measures: str | None
    measures_sub: str


WINDOWS = (
    Window("week", "week", 1, "this week", "last_7_days", "last 7 days"),
    Window("four_weeks", "last 4 weeks", 4, "in the last 4 weeks", "last_28_days", "last 28 days"),
    Window("all", "all time", None, "in every week on record", None, "no all-time window"),
)


class Tile(NamedTuple):
    question: str
    value: str | None
    caption: str


Reading = tuple[str | None, str]


def _weeks(snapshot: dict, window: Window) -> list[dict]:
    weeks = (snapshot.get("evals") or {}).get("weeks") or []
    return weeks[:window.weeks]


def _metric(snapshot: dict, metric: str) -> float | None:
    weeks = _weeks(snapshot, WINDOWS[0])
    return _value(_ROWS[metric], weeks, 0) if weeks else None


def _total(weeks: list[dict], metric: str, kind_name: str) -> float | None:
    kind, total = KINDS[kind_name], 0.0
    for i in range(len(weeks)):
        value = _value(_ROWS[metric], weeks, i)
        shown = None if value is None else _half_up(value * kind.scale, kind.digits)
        if shown is None:
            return None
        total += shown
    return total if weeks else None


def _span(weeks: list[dict]) -> str | None:
    if not weeks:
        return None
    if len(weeks) == 1:
        return TEXT["week_of"] + weeks[0]["week"]
    return f'{len(weeks)}{TEXT["weeks"]}{weeks[-1]["week"]}{TEXT["to"]}{weeks[0]["week"]}'


def _shown(kind_name: str, value: float | None) -> str | None:
    kind = KINDS[kind_name]
    shown = None if value is None else _half_up(value * kind.scale, kind.digits)
    return None if shown is None else _format(kind, shown, kind.suffix, False)


def _interventions(snapshot: dict, window: Window) -> Reading:
    weeks = _weeks(snapshot, window)
    span = _span(weeks)
    caption = f'{TEXT["stepped_in"]} · {span}' if span else TEXT["stepped_in"]
    return _shown("count", _total(weeks, "max-interventions", "count")), caption


def _first_pass(snapshot: dict, window: Window) -> Reading:
    return _shown("rate", _metric(snapshot, "first-pass-approve-rate")), TEXT["first_review"]


def _cycle(snapshot: dict, window: Window) -> Reading:
    if window.key != "week":
        return None, TEXT["no_add"]
    p90 = _shown("hours", _metric(snapshot, "cycle-time-p90-hours")) or TEXT["unknown"]
    return _shown("hours", _metric(snapshot, "cycle-time-p50-hours")), TEXT["median"] + p90 + TEXT["at_90th"]


def _cost(snapshot: dict, window: Window) -> Reading:
    rollup = snapshot.get("telemetry")
    if not rollup or rollup.get("state") not in ("ok", "empty"):
        return None, TEXT["no_telemetry"]
    totals, jobs = rollup["totals"], rollup["totals"]["jobs"]
    names = [row["name"] for row in rollup["by_harness"] if row["priced_jobs"]]
    reporters = f'{", ".join(names)} report{"s" if len(names) == 1 else ""} cost' if names else TEXT["no_reporter"]
    return (_usd(totals["cost_usd"]) if totals["priced_jobs"] else None,
            f'last {rollup["window_days"]} days · {jobs:,} job{"" if jobs == 1 else "s"} · {reporters}')


def _wasted(snapshot: dict, window: Window) -> Reading:
    weeks = _weeks(snapshot, window)
    productive, wasted = _total(weeks, "productive-cost-usd", "usd"), _total(weeks, "wasted-cost-usd", "usd")
    if productive is None or wasted is None:
        return None, TEXT["no_spend"]
    spent = productive + wasted
    return (_shown("rate", wasted / spent) if spent else None,
            f'{_shown("usd", wasted)} wasted of {_shown("usd", spent)} spent')


TILES: tuple[tuple[str, Callable[[dict, Window], Reading]], ...] = (
    ("Does it ship without me?", _interventions),
    ("Right the first time?", _first_pass),
    ("How fast?", _cycle),
    ("What did it cost?", _cost),
    ("How much was wasted?", _wasted),
)


def tiles(snapshot: dict, window: Window = WINDOWS[0]) -> list[Tile]:
    return [Tile(question, *build(snapshot, window)) for question, build in TILES]


class Bar(NamedTuple):
    label: str
    n: int
    share: str
    width: str


class Fact(NamedTuple):
    label: str
    value: str | None


class Rounds(NamedTuple):
    total: int
    bars: list[Bar]
    weekly: list[Fact]
    done: int
    failed: int
    finished: str


class Handoffs(NamedTuple):
    lit: int | None
    counts: list[Fact]
    wakes: Fact


class TokenRow(NamedTuple):
    name: str
    jobs: str
    tokens_in: str
    tokens_cached: str
    tokens_out: str
    cost: str | None
    estimated: bool
    is_total: bool = False


class Tokens(NamedTuple):
    window_days: int
    rows: list[TokenRow]
    total: TokenRow | None
    unknown_cost_total: int | None
    unknown_by_harness: list[tuple[str, int]]
    unmetered: int
    foot: str | None


class ModelRow(NamedTuple):
    role: str
    harness: str
    model: str | None
    risk: str | None
    share: str | None
    jobs: str
    rounds_to_approve: str | None
    fix_rounds: str | None
    cost: str | None
    estimated: bool


class Models(NamedTuple):
    version: int | None
    since: float | None
    sub: str
    rows: list[ModelRow]
    empty: str


class AccountRow(NamedTuple):
    account: str
    jobs: str
    tokens_in: str
    tokens_cached: str
    tokens_out: str
    shadow_usd: str


class Digest(NamedTuple):
    sub: str
    present: bool
    failure_causes: list[Fact]
    conflict_files: list[Fact]
    decisions: list[Fact]
    overruled_reasons: list[Fact]
    qa_by_runner: list[Fact]
    account_totals: list[AccountRow]


class ScorecardRow(NamedTuple):
    role: str
    harness: str
    model: str | None
    effort: str | None
    jobs: str
    tickets: str
    r1_approve: str | None
    avg_rounds: str | None
    fail_rate: str | None
    exit0_fail: str | None
    avg_tokens: str | None
    median_time: str | None
    shadow_usd: str | None


class Scorecard(NamedTuple):
    sub: str
    present: bool
    rows: list[ScorecardRow]


class Day(NamedTuple):
    n: int
    height: str
    label: str


class Shipped(NamedTuple):
    total: int
    days: list[Day]


DAYS = 14
DAY_SECONDS = 86400


class FactSpec(NamedTuple):
    label: str
    block: str
    span: str | None
    field: str
    format: str


MEASURES: tuple[tuple[str, str, tuple[FactSpec, ...]], ...] = (
    ("How long do I hold things up?", "Time a ticket waits on you", (
        FactSpec("median wait", "wait_on_approver", None, "p50_seconds", "duration"),
        FactSpec("90th percentile", "wait_on_approver", None, "p90_seconds", "duration"),
        FactSpec("tickets timed", "wait_on_approver", None, "tickets", "count"),
        FactSpec("waiting on you now", "wait_on_approver", "waiting_now", "count", "count"),
        FactSpec("oldest waiting", "wait_on_approver", "waiting_now", "oldest_seconds", "duration"),
    )),
    ("How much of a ticket is waiting?", "Working time against total time", (
        FactSpec("median working share", "flow", None, "working_share_p50", "share"),
        FactSpec("shipped tickets timed", "flow", None, "tickets", "count"),
        FactSpec("landing to prod median", "landing_to_prod", None, "p50_seconds", "duration"),
        FactSpec("landing to prod 90th", "landing_to_prod", None, "p90_seconds", "duration"),
    )),
    ("Is the capacity used?", "Share of slots busy", (
        FactSpec("slots busy", "capacity", None, "busy_share", "share"),
        FactSpec("jobs timed", "capacity", None, "jobs_timed", "count"),
    )),
    ("Does CI slow the line?", "Wait for a runner, and red runs", (
        FactSpec("runner wait median", "ci", None, "runner_wait_p50_seconds", "duration"),
        FactSpec("runner wait 90th", "ci", None, "runner_wait_p90_seconds", "duration"),
        FactSpec("runner waits", "ci", None, "runner_waits", "count"),
        FactSpec("red runs", "ci", None, "red_runs", "count"),
    )),
    ("Did shipped work hold?", "Fixes or reverts within 7 days of ship", (
        FactSpec("held cleanly", "shipped_hold", None, "held_share", "share"),
        FactSpec("shipped timed", "shipped_hold", None, "tickets", "count"),
        FactSpec("regressions", "shipped_hold", None, "regressions", "count"),
        FactSpec("reverts", "shipped_hold", None, "reverts", "count"),
        FactSpec("main breaks", "shipped_hold", None, "main_breaks", "count"),
    )),
)
FORMATS: dict[str, Callable[[float], str]] = {
    "count": _num,
    "duration": duration,
    "share": lambda v: f"{math.floor(v * 100 + 0.5)}%",
}


class Measure(NamedTuple):
    question: str
    metric: str
    facts: list[Fact]


def _known(value: object) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _pct100(value: float) -> str:
    return f"{_tenths(math.floor(value * 10 + 0.5))}%"


def _rollup_sub(snapshot: dict) -> str:
    weeks = _weeks(snapshot, WINDOWS[0])
    return TEXT["week_of"] + weeks[0]["week"] if weeks else TEXT["latest_report"]


def _qa_runner(row: dict) -> str:
    text = f'{_num(row["passed"])} / {_num(row["failed"])} / {_num(row["blocked"])} / {_num(row["cancelled"])}'
    time = []
    if row.get("lanes"):
        time.append(f'{_num(row["lanes"])}{TEXT["lanes"]}{_shown("hours", row.get("lane_hours") or 0)}')
    if row.get("queue_wait_hours"):
        time.append(f'{_shown("hours", row["queue_wait_hours"])}{TEXT["wait"]}')
    return " · ".join([text, ", ".join(time)]) if time else text


def digest_view(snapshot: dict) -> Digest:
    sub = _rollup_sub(snapshot)
    raw = (snapshot.get("evals") or {}).get("weekly_digest")
    if not isinstance(raw, dict):
        return Digest(sub, False, [], [], [], [], [], [])
    failure_causes = [Fact(str(r["cause"]), _num(r["count"])) for r in raw.get("failure_causes") or []]
    conflict_files = [Fact(str(r["path"]), _num(r["count"])) for r in raw.get("conflict_files") or []]
    dec = raw.get("decisions") or {}
    decisions = [
        Fact(TEXT["another_round"], _num(dec.get("another_round", 0))),
        Fact(TEXT["overrule"], _num(dec.get("overrule", 0))),
        Fact(TEXT["split"], _num(dec.get("split", 0))),
    ]
    overruled_reasons = [Fact(str(r["cause"]), _num(r["count"])) for r in raw.get("overruled_reasons") or []]
    qa_by_runner = [Fact(str(r["runner"]), _qa_runner(r)) for r in raw.get("qa_by_runner") or []]
    account_totals = [
        AccountRow(
            str(r["account"]),
            _num(r["jobs"]),
            _num(r["tokens_in"]),
            _num(r["tokens_cached"]),
            _num(r["tokens_out"]),
            _usd(r["shadow_usd"]),
        )
        for r in raw.get("account_totals") or []
    ]
    return Digest(sub, True, failure_causes, conflict_files, decisions, overruled_reasons, qa_by_runner, account_totals)


def scorecard_view(snapshot: dict) -> Scorecard:
    sub = _rollup_sub(snapshot)
    raw = (snapshot.get("evals") or {}).get("model_scorecard")
    if not isinstance(raw, list):
        return Scorecard(sub, False, [])
    rows: list[ScorecardRow] = []
    for row in raw:
        r1 = _known(row.get("r1_approve_pct"))
        rounds = _known(row.get("avg_review_rounds"))
        fail = _known(row.get("fail_pct"))
        exit0 = _known(row.get("exit0_fail_pct"))
        avg_tokens = _known(row.get("avg_total_tokens"))
        elapsed = _known(row.get("median_elapsed_seconds"))
        shadow = _known(row.get("shadow_usd_per_ticket"))
        rows.append(ScorecardRow(
            str(row["role"]),
            str(row["harness"]),
            row.get("model") or None,
            row.get("effort") or None,
            _num(row["jobs"]),
            _num(row["tickets"]),
            None if r1 is None else _pct100(r1),
            None if rounds is None else _tenths(math.floor(rounds * 10 + 0.5)),
            None if fail is None else _pct100(fail),
            None if exit0 is None else _pct100(exit0),
            None if avg_tokens is None else _num(math.floor(avg_tokens + 0.5)),
            None if elapsed is None else duration(elapsed),
            None if shadow is None else _usd(shadow),
        ))
    return Scorecard(sub, True, rows)


class OutcomeRow(NamedTuple):
    label: str
    current: str | None
    baseline: str | None
    change: str | None
    basis: str
    covered: str


class Outcomes(NamedTuple):
    sub: str
    empty: str | None
    facts: list[Fact]
    rows: list[OutcomeRow]
    note: str | None


def _day_span(window: object) -> str:
    window = window if isinstance(window, dict) else {}
    since, until = (window[key][:10] if key in window else None for key in ("since", "until"))
    if since and until:
        return since + TEXT["to"] + until
    if since or until:
        return TEXT["from"] + since if since else TEXT["until"] + until
    return TEXT["no_window"]


def _outcome_value(kind_name: str, value: object, signed: bool = False) -> str | None:
    kind, number = OUTCOME_KINDS[kind_name], _known(value)
    shown = None if number is None else _half_up(number * kind.scale, kind.digits)
    if shown is None:
        return None
    return _format(kind, shown, kind.delta_suffix if signed else kind.suffix, signed)


def _sample(sample: dict) -> str:
    return _num(sample["outcomes"]) + TEXT["outcomes_n"] + _num(sample["settled"]) + TEXT["settled_n"]


def outcomes_view(snapshot: dict, window: Window = WINDOWS[0]) -> Outcomes:
    card = (snapshot.get("evals") or {}).get("release_scorecard")
    if not isinstance(card, dict):
        return Outcomes(TEXT["latest_report"], TEXT["no_release"], [], [], None)
    project = TEXT["all_projects"] if card["project"] == "all" else card["project"]
    span = _day_span(card.get("window"))
    sub = project + " · " + span
    current, baseline = card.get("current"), card.get("baseline")
    if current is None or card["state"] not in READABLE:
        return Outcomes(sub, TEXT.get(card["state"], TEXT["invalid"]), [], [], None)
    comparison = card.get("comparison")
    compared = span + TEXT["against"] + _day_span(card["baseline_window"]) if "baseline_window" in card else span
    if comparison is None:
        sample = _num(current["outcomes"]) + TEXT["no_baseline_n"]
        assessment = TEXT.get(card["state"], TEXT["invalid"])
    else:
        sample = _sample(comparison["sample"]["current"]) + TEXT["baseline_n"] + _sample(comparison["sample"]["baseline"])
        assessment = TEXT.get(comparison["assessment"], comparison["assessment"])
    facts = [Fact(TEXT["compared"], compared), Fact(TEXT["sample"], sample), Fact(TEXT["assessment"], assessment)]
    rows = []
    for label, field, part, delta, kind in OUTCOME_ROWS:
        now, before = current[field], (baseline or {}).get(field)
        rows.append(OutcomeRow(
            label,
            _outcome_value(kind, now[part]),
            None if before is None else _outcome_value(kind, before[part]),
            None if comparison is None else _outcome_value(kind, comparison["delta"][delta], True),
            now["label"],
            f'{_num(now["covered"])} of {_num(now["total"])}',
        ))
    throughput = _span(_weeks(snapshot, window))
    note = None if throughput is None else TEXT["throughput_note"] + throughput + TEXT["comparison_note"]
    return Outcomes(sub, None, facts, rows, note)


def shipped_view(snapshot: dict) -> Shipped:
    now, counts = snapshot["generated_at_epoch"], [0] * DAYS
    for row in snapshot["tickets"]:
        at = _known(row.get("shipped_at"))
        age = None if at is None else now - at
        if age is not None and 0 <= age < DAYS * DAY_SECONDS:
            counts[DAYS - 1 - math.floor(age / DAY_SECONDS)] += 1
    top = max(counts)
    days = []
    for i, n in enumerate(counts):
        ago = DAYS - 1 - i
        label = (f'{_num(n)}{TEXT["last_day"]}' if not ago
                 else f'{_num(n)}{TEXT["between"]}{ago + 1}{TEXT["and"]}{ago}{TEXT["days_ago"]}')
        days.append(Day(n, f"{_tenths((2000 * n + top) // (2 * top)) if top else '0.0'}%", label))
    return Shipped(sum(counts), days)


def _leaf(snapshot: dict, window: Window, block: str, span: str | None, field: str) -> float | None:
    node = snapshot.get("measures")
    for key in (block, span or window.measures, field):
        if key is None or not isinstance(node, dict):
            return None
        node = node.get(key)
    return _known(node)


def measures_view(snapshot: dict, window: Window = WINDOWS[0]) -> list[Measure]:
    measures = []
    for question, metric, specs in MEASURES:
        facts = []
        for spec in specs:
            value = _leaf(snapshot, window, spec.block, spec.span, spec.field)
            facts.append(Fact(spec.label, None if value is None else FORMATS[spec.format](value)))
        measures.append(Measure(question, metric, facts))
    return measures


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(math.floor(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _measure_value(row: dict, key: str) -> float | None:
    measure = row.get(key)
    return None if measure is None else measure.get("value")


def tokens_view(snapshot: dict) -> Tokens:
    rollup = snapshot.get("telemetry")
    has_rollup = bool(rollup and rollup.get("state") in ("ok", "empty"))
    window_days = rollup["window_days"] if has_rollup else 7
    by_harness = (rollup.get("by_harness") or []) if has_rollup else []
    unknown_counts: dict[str, int] = {}
    rows: list[TokenRow] = []
    total_cost = 0.0
    has_total_cost = False
    for h in by_harness:
        name = h["name"]
        if "effective_cost_usd" in h:
            cost_val: float | None = h["effective_cost_usd"]
            estimated = bool(h.get("estimated_jobs"))
        elif h["priced_jobs"] > 0:
            cost_val = h["cost_usd"]
            estimated = False
        else:
            cost_val = None
            estimated = False
        unknown_jobs = h["cost_unknown_jobs"] if "cost_unknown_jobs" in h else max(0, h["jobs"] - h["priced_jobs"])
        if unknown_jobs > 0:
            unknown_counts[name] = unknown_counts.get(name, 0) + unknown_jobs
        if cost_val is not None:
            total_cost += cost_val
            has_total_cost = True
        rows.append(TokenRow(
            name,
            _num(h["jobs"]),
            _num(h["tokens_in"]),
            _num(h["tokens_cached"]),
            _num(h["tokens_out"]),
            None if cost_val is None else _usd(cost_val),
            estimated,
        ))

    totals = rollup.get("totals") if has_rollup else None
    total = (
        TokenRow(
            TEXT["all"],
            _num(totals["jobs"]),
            _compact(totals["tokens_in"]),
            "",
            _compact(totals["tokens_out"]),
            _usd(total_cost) if has_total_cost else None,
            any(r.estimated for r in rows),
            True,
        )
        if rows and totals is not None
        else None
    )

    unknown_by_harness = sorted(unknown_counts.items(), key=lambda pair: (-pair[1], pair[0]))
    unmetered = totals["unmetered_jobs"] if totals is not None else 0
    if has_rollup:
        unknown_cost_total: int | None = sum(count for _, count in unknown_by_harness)
        foot: str | None = f'{_num(unknown_cost_total)} job{"" if unknown_cost_total == 1 else "s"} with unknown cost'
        if unknown_by_harness:
            foot += f' ({", ".join(f"{name} {_num(n)}" for name, n in unknown_by_harness)})'
        if unmetered > 0:
            foot += f' · {_num(unmetered)}{TEXT["no_token_usage"]}'
    else:
        unknown_cost_total = None
        foot = None

    return Tokens(window_days, rows, total, unknown_cost_total, unknown_by_harness, unmetered, foot)


def models_view(snapshot: dict) -> Models:
    since_mix = (snapshot.get("harness_report") or {}).get("since_mix") or {}
    version = since_mix.get("version")
    since = since_mix.get("since")
    saved = None if since is None else _utc(since)
    if version is not None and saved is not None:
        sub = f"mix version {version} · saved {saved}"
        empty = f'{TEXT["no_mix_jobs"]} Mix version {version}, saved {saved}.'
    elif version is not None:
        sub = f"mix version {version}"
        empty = f'{TEXT["no_mix_jobs"]} Mix version {version}.'
    elif saved is not None:
        sub = f'{TEXT["tracked_defaults"]} · saved {saved}'
        empty = f'{TEXT["no_mix_jobs"]} Tracked defaults, saved {saved}.'
    else:
        sub = TEXT["tracked_defaults"]
        empty = f'{TEXT["no_mix_jobs"]} Tracked defaults (not saved yet).'

    rows: list[ModelRow] = []
    for row in since_mix.get("rows") or []:
        share_v = _measure_value(row, "share")
        rounds_v = _measure_value(row, "rounds_to_approve")
        fix_v = _measure_value(row, "fix_rounds")
        cost_v = _measure_value(row, "cost_usd")
        rows.append(ModelRow(
            str(row["role"]),
            str(row["harness"]),
            row.get("model"),
            row.get("risk"),
            None if share_v is None else f"{math.floor(share_v * 100 + 0.5)}%",
            _num(row["jobs"]),
            None if rounds_v is None else _tenths(math.floor(rounds_v * 10 + 0.5)),
            None if fix_v is None else _tenths(math.floor(fix_v * 10 + 0.5)),
            None if cost_v is None else _usd(cost_v),
            bool(row.get("cost_estimated")),
        ))
    return Models(version, since, sub, rows, empty)


def _count(snapshot: dict, window: Window, metric: str) -> str | None:
    return _shown("count", _total(_weeks(snapshot, window), metric, "count"))


def rounds_view(snapshot: dict, window: Window = WINDOWS[0]) -> Rounds:
    shipped = [row for row in snapshot["tickets"] if row["state"] in SHIPPED]
    total, counts = len(shipped), [0] * len(ROUND_BUCKETS)
    for row in shipped:
        counts[min(row["round"], len(ROUND_BUCKETS) - 1)] += 1
    top = max(counts)
    bars = [Bar(label, n, f"{(200 * n + total) // (2 * total)}%", f"{_tenths((2000 * n + top) // (2 * top))}%")
            for label, n in zip(ROUND_BUCKETS, counts)] if total else []
    weekly = [
        Fact(TEXT["cap"], _shown("rate", _metric(snapshot, "cap-rate"))),
        Fact(TEXT["failed"] + window.per, _count(snapshot, window, "failed-jobs")),
        Fact(TEXT["stuck"] + window.per, _count(snapshot, window, "stuck-jobs")),
        Fact(TEXT["poll_errors"] + window.per, _count(snapshot, window, "poll-errors")),
    ]
    life = snapshot["queue"]["totals"]
    done, failed = life["done"], life["failed"]
    ended = done + failed
    finished = (f'{math.floor(100 * done / ended + 0.5)}{TEXT["of"]}{_num(ended)}{TEXT["finished"]}' if ended
                else TEXT["no_finished"])
    return Rounds(total, bars, weekly, done, failed, finished)


def handoffs_view(snapshot: dict, window: Window = WINDOWS[0]) -> Handoffs:
    savings = snapshot["handoff_savings"]
    share = savings["scripted_share"]
    counts = [Fact(TEXT[key], _num(savings[key]))
              for key in ("scripted", "bot_to_bot", "engine_handled", "engine_escalated")]
    return Handoffs(None if share is None else math.floor(share * 100 + 0.5), counts,
                    Fact(TEXT["wakes"] + window.per, _count(snapshot, window, "wasted-wakes")))


def _h2(title: str, sub: str) -> str:
    return (f'<h2 class="mc-rp-h2"><span><span class="mc-rp-sq" aria-hidden="true"></span>{_e(title)}</span>'
            f'<span class="mc-rp-sub">{_e(sub)}</span></h2>')


def _fact(fact: Fact, id_: str | None = None) -> str:
    ident = f' id="{id_}"' if id_ else ""
    return (f'<div class="mc-rp-kv"{ident}><span>{_e(fact.label)}</span>'
            f'<b>{_e(fact.value or TEXT["unknown"])}</b></div>')


def _bar(bar: Bar, first: bool) -> str:
    fill, ink = ("mc-rp-fill mc-rp-zero", ' class="mc-rp-ok"') if first else ("mc-rp-fill", "")
    return (
        f'<div class="mc-rp-bar"><span class="mc-rp-bk">{_e(bar.label)}</span>'
        f'<span class="mc-rp-track" aria-hidden="true"><span class="{fill}" style="width:{bar.width}">'
        f'</span></span><span class="mc-rp-bn"><b{ink}>{_num(bar.n)}</b> · {bar.share}</span></div>'
    )


def _rounds_html(view: Rounds) -> str:
    bars = ('<div class="mc-rp-bars">' + "".join(_bar(bar, i == 0) for i, bar in enumerate(view.bars)) + "</div>"
            if view.bars else f'<p class="mc-rp-empty">{_e(TEXT["no_shipped"])}</p>')
    weekly = "".join(_fact(fact) for fact in view.weekly)
    return (
        f'<section class="mc-rp-pan mc-rp-rounds">{_h2(TEXT["rounds"], _num(view.total) + TEXT["shipped"])}{bars}'
        f'<div class="mc-rp-kvs"><div id="mc-rp-weekly">{weekly}</div>'
        f'<div class="mc-rp-kv"><span>{_e(TEXT["lifetime"])}</span><span class="mc-rp-life">'
        f'<b class="mc-rp-ok">{_num(view.done)}</b>{_e(TEXT["done"])}<b class="mc-rp-bad">{_num(view.failed)}</b>'
        f'{_e(TEXT["failed_jobs"])}{_e(view.finished)}</span></div></div></section>'
    )


def _handoffs_html(view: Handoffs) -> str:
    cells = "".join('<span class="mc-rp-s"></span>' if view.lit is not None and i < view.lit else "<span></span>"
                    for i in range(100))
    waffle = "mc-rp-waffle" if view.lit is not None else "mc-rp-waffle mc-rp-none"
    share = TEXT["no_share"] if view.lit is None else f"{view.lit}%"
    caption = TEXT["no_handoffs"] if view.lit is None else TEXT["by_script"]
    return (
        f'<section class="mc-rp-pan mc-rp-hands">{_h2(TEXT["hands"], TEXT["share_def"])}'
        f'<div class="mc-rp-share"><div class="{waffle}" aria-hidden="true">{cells}</div>'
        f'<div class="mc-rp-said"><span class="mc-rp-big">{_e(share)}</span>'
        f'<span class="mc-rp-cap">{_e(caption)}</span></div></div>'
        f'<div class="mc-rp-kvs">{"".join(_fact(fact) for fact in view.counts)}{_fact(view.wakes, "mc-rp-wakes")}</div>'
        "</section>"
    )


def _harness_tint(name: str) -> str:
    return f"mc-rp-h-{name}" if name in HARNESS_TINTS else ""


def _cost_text(cost: str | None, estimated: bool) -> str | None:
    if cost is None:
        return None
    return cost + TEXT["estimated"] if estimated else cost


def _cell(label: str, value: str | None, *, left: bool = False, cls: str = "", bold: bool = False) -> str:
    td = "mc-rp-td mc-rp-l" if left else "mc-rp-td"
    if value is None:
        inner = f'<span class="mc-rp-v mc-rp-muted">{_e(TEXT["unknown"])}</span>'
    else:
        tag = "b" if bold else "span"
        vcls = f"mc-rp-v {cls}" if cls else "mc-rp-v"
        inner = f'<{tag} class="{vcls}">{_e(value)}</{tag}>'
    return f'<span class="{td}"><span class="mc-rp-cl">{_e(label)}</span>{inner}</span>'


def _tokens_row_html(row: TokenRow) -> str:
    cached = (
        '<span class="mc-rp-td mc-rp-empty-cell"></span>'
        if row.is_total
        else _cell(TOKEN_COLS[3], row.tokens_cached)
    )
    return (
        '<div class="mc-rp-g6 mc-rp-tr">'
        f'{_cell(TOKEN_COLS[0], row.name, left=True, cls=_harness_tint(row.name))}'
        f'{_cell(TOKEN_COLS[1], row.jobs)}'
        f'{_cell(TOKEN_COLS[2], row.tokens_in)}'
        f'{cached}'
        f'{_cell(TOKEN_COLS[4], row.tokens_out)}'
        f'{_cell(TOKEN_COLS[5], _cost_text(row.cost, row.estimated), bold=True)}'
        "</div>"
    )


def _tokens_html(view: Tokens) -> str:
    sub = f'{TEXT["tokens_sub_prefix"]}{view.window_days}{TEXT["tokens_sub_suffix"]}'
    if view.rows:
        head = '<div class="mc-rp-g6 mc-rp-th">' + "".join(
            f'<span class="mc-rp-td{" mc-rp-l" if i == 0 else ""}">{_e(col)}</span>'
            for i, col in enumerate(TOKEN_COLS)
        ) + "</div>"
        body = head + "".join(_tokens_row_html(r) for r in view.rows)
        if view.total is not None:
            body += _tokens_row_html(view.total)
    else:
        body = f'<p class="mc-rp-empty">{_e(TEXT["no_telemetry"])}</p>'
    foot = f'<p class="mc-rp-foot">{_e(view.foot)}</p>' if view.foot is not None else ""
    return f'<section class="mc-rp-pan mc-rp-tokens">{_h2(TEXT["tokens"], sub)}{body}{foot}</section>'


def _model_row_html(row: ModelRow) -> str:
    return (
        '<div class="mc-rp-g9 mc-rp-tr">'
        f'{_cell(MODEL_COLS[0], row.role, left=True, bold=True)}'
        f'{_cell(MODEL_COLS[1], row.harness, left=True, cls=_harness_tint(row.harness))}'
        f'{_cell(MODEL_COLS[2], row.model, left=True)}'
        f'{_cell(MODEL_COLS[3], row.risk, left=True)}'
        f'{_cell(MODEL_COLS[4], row.share)}'
        f'{_cell(MODEL_COLS[5], row.jobs)}'
        f'{_cell(MODEL_COLS[6], row.rounds_to_approve)}'
        f'{_cell(MODEL_COLS[7], row.fix_rounds)}'
        f'{_cell(MODEL_COLS[8], _cost_text(row.cost, row.estimated), bold=True)}'
        "</div>"
    )


def _models_inner_html(view: Models) -> str:
    if view.rows:
        head = '<div class="mc-rp-g9 mc-rp-th">' + "".join(
            f'<span class="mc-rp-td{" mc-rp-l" if i < 4 else ""}">{_e(col)}</span>'
            for i, col in enumerate(MODEL_COLS)
        ) + "</div>"
        body = head + "".join(_model_row_html(r) for r in view.rows)
    else:
        body = f'<p class="mc-rp-empty">{_e(view.empty)}</p>'
    return f'{_h2(TEXT["models"], view.sub)}{body}<p class="mc-rp-note">{_e(TEXT["models_note"])}</p>'


def _digest_rows_html(rows: list[Fact]) -> str:
    if not rows:
        return f'<span class="mc-rp-cap">{_e(TEXT["none_recorded"])}</span>'
    return "".join(
        f'<div class="mc-rp-mf"><span>{_e(fact.label)}</span>'
        f'<b>{_e(TEXT["unknown"] if fact.value is None else fact.value)}</b></div>'
        for fact in rows
    )


def _digest_card(title: str, rows: list[Fact], *, note: str | None = None, extra: str = "") -> str:
    head = f'<span class="mc-rp-lab">{_e(title)}</span>'
    if note is not None:
        head += f'<span class="mc-rp-cap">{_e(note)}</span>'
    return f'<div class="mc-rp-mcard">{head}{_digest_rows_html(rows)}{extra}</div>'


def _account_row_html(row: AccountRow) -> str:
    return (
        '<div class="mc-rp-g6 mc-rp-tr">'
        f'{_cell(ACCOUNT_COLS[0], row.account, left=True)}'
        f'{_cell(ACCOUNT_COLS[1], row.jobs)}'
        f'{_cell(ACCOUNT_COLS[2], row.tokens_in)}'
        f'{_cell(ACCOUNT_COLS[3], row.tokens_cached)}'
        f'{_cell(ACCOUNT_COLS[4], row.tokens_out)}'
        f'{_cell(ACCOUNT_COLS[5], row.shadow_usd, bold=True)}'
        "</div>"
    )


def _digest_inner_html(view: Digest) -> str:
    if not view.present:
        return f'{_h2(TEXT["digest"], view.sub)}<p class="mc-rp-empty">{_e(TEXT["no_digest"])}</p>'
    overruled = f'<span class="mc-rp-lab">{_e(TEXT["overruled_reasons"])}</span>{_digest_rows_html(view.overruled_reasons)}'
    cards = (
        _digest_card(TEXT["failure_causes"], view.failure_causes)
        + _digest_card(TEXT["conflict_files"], view.conflict_files)
        + _digest_card(TEXT["decisions_overrules"], view.decisions, extra=overruled)
        + _digest_card(TEXT["qa_by_runner"], view.qa_by_runner, note=TEXT["qa_legend"])
    )
    if view.account_totals:
        head = '<div class="mc-rp-g6 mc-rp-th">' + "".join(
            f'<span class="mc-rp-td{" mc-rp-l" if i == 0 else ""}">{_e(col)}</span>'
            for i, col in enumerate(ACCOUNT_COLS)
        ) + "</div>"
        accounts = head + "".join(_account_row_html(r) for r in view.account_totals)
    else:
        accounts = f'<p class="mc-rp-empty">{_e(TEXT["none_recorded"])}</p>'
    return (
        f'{_h2(TEXT["digest"], view.sub)}<div class="mc-rp-mgrid">{cards}</div>'
        f'<h3 class="mc-rp-dsub">{_e(TEXT["account_totals"])}</h3>{accounts}'
    )


def _scorecard_row_html(row: ScorecardRow) -> str:
    return (
        '<div class="mc-rp-g11 mc-rp-tr">'
        f'{_cell(SCORECARD_COLS[0], row.role, left=True, bold=True)}'
        f'{_cell(SCORECARD_COLS[1], row.harness, left=True, cls=_harness_tint(row.harness))}'
        f'{_cell(SCORECARD_COLS[2], row.model, left=True)}'
        f'{_cell(SCORECARD_COLS[3], row.effort, left=True)}'
        f'{_cell(SCORECARD_COLS[4], row.jobs)}'
        f'{_cell(SCORECARD_COLS[5], row.tickets)}'
        f'{_cell(SCORECARD_COLS[6], row.r1_approve)}'
        f'{_cell(SCORECARD_COLS[7], row.avg_rounds)}'
        f'{_cell(SCORECARD_COLS[8], row.fail_rate)}'
        f'{_cell(SCORECARD_COLS[9], row.exit0_fail)}'
        f'{_cell(SCORECARD_COLS[10], row.avg_tokens)}'
        f'{_cell(SCORECARD_COLS[11], row.median_time)}'
        f'{_cell(SCORECARD_COLS[12], row.shadow_usd, bold=True)}'
        "</div>"
    )


def _scorecard_inner_html(view: Scorecard) -> str:
    if not view.present:
        body = f'<p class="mc-rp-empty">{_e(TEXT["no_scorecard"])}</p>'
    elif view.rows:
        head = '<div class="mc-rp-g11 mc-rp-th">' + "".join(
            f'<span class="mc-rp-td{" mc-rp-l" if i < 4 else ""}">{_e(col)}</span>'
            for i, col in enumerate(SCORECARD_COLS)
        ) + "</div>"
        body = head + "".join(_scorecard_row_html(r) for r in view.rows)
    else:
        body = f'<p class="mc-rp-empty">{_e(TEXT["empty_scorecard"])}</p>'
    return f'{_h2(TEXT["scorecard"], view.sub)}{body}'


def _outcome_row_html(row: OutcomeRow) -> str:
    cols = OUTCOME_COLS
    return (
        '<div class="mc-rp-g6 mc-rp-tr">'
        + _cell(cols[0], row.label, left=True, bold=True)
        + "".join(_outcome_cell(col, value) for col, value in zip(cols[1:4], (row.current, row.baseline, row.change)))
        + _cell(cols[4], row.basis, cls="mc-rp-muted" if row.basis == "unavailable" else "")
        + _cell(cols[5], row.covered)
        + "</div>"
    )


def _outcome_cell(label: str, value: str | None) -> str:
    return _cell(label, TEXT["unavailable"], cls="mc-rp-muted") if value is None else _cell(label, value)


def _outcomes_inner_html(view: Outcomes) -> str:
    if view.empty is not None:
        return f'{_h2(TEXT["outcomes"], view.sub)}<p class="mc-rp-empty">{_e(view.empty)}</p>'
    head = '<div class="mc-rp-g6 mc-rp-th">' + "".join(
        f'<span class="mc-rp-td{" mc-rp-l" if i == 0 else ""}">{_e(col)}</span>' for i, col in enumerate(OUTCOME_COLS)
    ) + "</div>"
    note = f'<p class="mc-rp-note">{_e(view.note)}</p>' if view.note is not None else ""
    return (
        f'{_h2(TEXT["outcomes"], view.sub)}<div class="mc-rp-kvs">{"".join(_fact(fact) for fact in view.facts)}</div>'
        f'{head}{"".join(_outcome_row_html(row) for row in view.rows)}{note}'
    )


def _shipped_html(view: Shipped) -> str:
    days = "".join(
        f'<li class="mc-rp-day" aria-label="{_e(day.label)}"><span class="mc-rp-dn">{_num(day.n)}</span>'
        f'<span class="mc-rp-col" aria-hidden="true"><span class="mc-rp-dfill" style="height:{day.height}">'
        "</span></span></li>"
        for day in view.days
    )
    return (
        f'<section class="mc-rp-pan mc-rp-shipped">{_h2(TEXT["shipped_per_day"], _num(view.total) + TEXT["shipped_sub"])}'
        f'<ol class="mc-rp-days">{days}</ol><div class="mc-rp-axis"><span>{_e(TEXT["two_weeks_ago"])}</span>'
        f'<span>{_e(TEXT["now"])}</span></div></section>'
    )


def _measure_html(measure: Measure) -> str:
    body = "".join(f'<div class="mc-rp-mf"><span>{_e(fact.label)}</span>'
                   f'<b>{_e(fact.value or TEXT["unknown"])}</b></div>' for fact in measure.facts)
    return (f'<div class="mc-rp-mcard"><span class="mc-rp-lab">{_e(measure.question)}</span>'
            f'<b class="mc-rp-metric">{_e(measure.metric)}</b>{body}</div>')


def _measures_html(measures: list[Measure], window: Window) -> str:
    cards = "".join(_measure_html(m) for m in measures)
    return f'{_h2(TEXT["measures"], window.measures_sub)}<div class="mc-rp-mgrid">{cards}</div>'


def _tile_html(tile: Tile) -> str:
    return (
        f'<div class="mc-rp-tile"><span class="mc-rp-lab">{_e(tile.question)}</span>'
        f'<span class="mc-rp-big">{_e(tile.value or TEXT["unknown"])}</span>'
        f'<span class="mc-rp-cap">{_e(tile.caption)}</span></div>'
    )


def _choice(group: str, key: str, label: str, pressed: bool) -> str:
    return (f'<button class="mc-rp-win" type="button" data-{group}="{_e(key)}" '
            f'aria-pressed="{"true" if pressed else "false"}">{_e(label)}</button>')


def _readiness_checks(project: dict, window: Window) -> list[Fact]:
    data = project.get("readiness")
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or data.get("repo") != project["repo"] or data.get("window", window.key) != window.key):
        return []
    items = data.get("items")
    if not isinstance(items, list):
        return []
    checks = []
    for item in items:
        if not isinstance(item, dict) or item.get("check") not in CHECKS:
            return []
        status = item.get("status")
        if not isinstance(status, str) or status not in READINESS_STATES:
            return []
        checks.append(Fact(item["check"], READINESS_STATES[status]))
    return checks


def _readiness_html(snapshot: dict, window: Window) -> str:
    head = _h2(TEXT["readiness"], TEXT["latest_assessment"])
    projects = snapshot.get("projects")
    if not isinstance(projects, list) or not all(
        isinstance(p, dict) and isinstance(p.get("repo"), str) and p["repo"].strip() for p in projects
    ):
        projects = []
    if projects:
        buttons = "".join(_choice("project", p["repo"], p["repo"], i == 0) for i, p in enumerate(projects))
        head += f'<div class="mc-rp-windows" role="group" aria-label="Project">{buttons}</div>'
    checks = _readiness_checks(projects[0], window) if projects else []
    if not checks:
        return head + f'<p class="mc-rp-note">{TEXT["no_assessment"]}</p>'
    gaps = projects[0]["readiness"].get("knowledge_gaps")
    if not isinstance(gaps, list) or not all(isinstance(g, str) and g.strip() for g in gaps):
        gaps = [TEXT["not_assessed"]]
    rows = "".join(f'<div class="mc-rp-mf"><span>{_e(g)}</span></div>' for g in gaps or [TEXT["none_recorded"]])
    return (
        f'{head}<div class="mc-rp-mgrid mc-rp-kvs">{_digest_card(TEXT["checks"], checks)}'
        f'<div class="mc-rp-mcard"><span class="mc-rp-lab">{TEXT["gaps"]}</span>{rows}</div></div>'
    )


def render_main(snapshot: dict, window: Window = WINDOWS[0]) -> str:
    line = _span(_weeks(snapshot, window)) or TEXT["no_week"]
    buttons = "".join(_choice("window", w.key, w.label, w == window) for w in WINDOWS)
    cells = "".join(_tile_html(t) for t in tiles(snapshot, window))
    return (
        '<div class="mc-rp"><div class="mc-rp-title"><span class="mc-rp-name" aria-hidden="true">Report</span>'
        f'<span class="mc-rp-week" id="mc-rp-week">{_e(line)}</span>'
        f'<div class="mc-rp-windows" id="mc-rp-windows" role="group" aria-label="Window">{buttons}</div></div>'
        f'<div class="mc-rp-tiles" id="mc-rp-tiles">{cells}</div>'
        f'<section class="mc-rp-pan" id="mc-rp-readiness" aria-label="{TEXT["readiness"]}">'
        f'{_readiness_html(snapshot, window)}</section>'
        f'<section class="mc-rp-pan mc-rp-outcomes" id="mc-rp-outcomes">'
        f'{_outcomes_inner_html(outcomes_view(snapshot, window))}</section>'
        f'<div class="mc-rp-row" id="mc-rp-ship">{_rounds_html(rounds_view(snapshot, window))}'
        f'{_handoffs_html(handoffs_view(snapshot, window))}</div>'
        f'<div class="mc-rp-row" id="mc-rp-usage">{_tokens_html(tokens_view(snapshot))}'
        f'{_shipped_html(shipped_view(snapshot))}</div>'
        f'<section class="mc-rp-pan mc-rp-models" id="mc-rp-models">'
        f'{_models_inner_html(models_view(snapshot))}</section>'
        f'<section class="mc-rp-pan mc-rp-digest" id="mc-rp-digest">'
        f'{_digest_inner_html(digest_view(snapshot))}</section>'
        f'<section class="mc-rp-pan mc-rp-scorecard" id="mc-rp-scorecard">'
        f'{_scorecard_inner_html(scorecard_view(snapshot))}</section>'
        f'<section class="mc-rp-pan mc-rp-measures" id="mc-rp-measures">'
        f'{_measures_html(measures_view(snapshot, window), window)}</section></div>'
    )


_EVALS_CONFIG = {
    "rows": [asdict(row) for row in EVAL_ROWS],
    "kinds": {name: asdict(kind) for name, kind in KINDS.items()},
    "keep": KEEP,
    "metric_keys": METRIC_KEYS,
    "unrecorded": UNRECORDED,
    "rollups": ROLLUP_SCHEMA,
}
_REPORT_CONFIG = {
    "questions": [question for question, _ in TILES],
    "text": TEXT,
    "windows": [w._asdict() for w in WINDOWS],
    "checks": CHECKS,
    "readiness_states": READINESS_STATES,
    "token_cols": list(TOKEN_COLS),
    "model_cols": list(MODEL_COLS),
    "account_cols": list(ACCOUNT_COLS),
    "scorecard_cols": list(SCORECARD_COLS),
    "outcome_cols": list(OUTCOME_COLS),
    "outcome_kinds": {name: asdict(kind) for name, kind in OUTCOME_KINDS.items()},
    "outcome_rows": OUTCOME_ROWS,
    "readable": READABLE,
    "harnesses": sorted(HARNESS_TINTS),
    "measures": MEASURES,
    "days": DAYS,
}
CSS = read_asset("css/report.css")
SCRIPT = (
    read_asset("js/report.js")
    .replace("__EVALS__", json.dumps(_EVALS_CONFIG, separators=(",", ":")))
    .replace("__REPORT__", json.dumps(_REPORT_CONFIG, separators=(",", ":")))
)
