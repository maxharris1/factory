"""Weekly eval report (docs/SPEC.md section 11 and F1-14).

The report reads one directory. It does not contact GitHub or Linear.
Fixtures use that directory until F1-10 has logs. A weekly run points
--input at the collected directory and may set --since and --until
(inclusive, UTC, YYYY-MM-DDTHH:MM:SSZ).

Inputs, all local, and none read from outside the directory:

- orch.yml, validated by lib.orch_yml
- projects/<repo>/factory.md, validated by lib.factory_md
- dispatcher.log, one event per line
- comment files named by the log, parsed by lib.handoff
- model-findings.txt, optional

dispatcher.log lines:

    TIMESTAMP repo=<owner/name> ticket=<id> [pr=<n>] enter state=<state>
    TIMESTAMP repo=<owner/name> ticket=<id> [pr=<n>] comment path=<relative>
    TIMESTAMP repo=<owner/name> ticket=<id> [pr=<n>] wake role=<token> reason=<token> [wasted=yes] [handled=<token>]
    TIMESTAMP repo=<owner/name> ticket=<id> [pr=<n>] end
    TIMESTAMP repo=<owner/name> [pr=<n>] message from=<bot> to=<bot> [kind=<token>]

A run is one (repo, ticket). The ticket id is a GitHub number or a
Linear id such as ENG-42, so Intake, Questions and Planning rows log
before any PR exists.

The whole log is measured, then clipped to the window. State dwell
time is the gap between an enter and the next enter or end for that
ticket, clipped to [since, until]. With --until, a state still open at
the end of the log is measured to until. Without it, the state is listed
under open states. Wakes, verdicts, stuck rows and transitions count
when their event is in the window. A run counts when it has an event in
the window or a dwell that overlaps it. Chart comparison uses the
section 4.1 edges. post-merge is on the chart and is still reported,
because Phase 1 configures no post_merge.

A line that does not parse is skipped. The report counts the skipped
lines, and each one is a warning naming its line number and fault.

A message line is one manual bot-to-bot handoff and belongs to no run.
Message lines in the window are counted against comment lines in the
window, per repo and ISO week.

A wake is wasted when wasted=yes, when reason=nobody, or when handled
repeats for that ticket, including a first handling before the window.

Review rounds are the max verdict round in the window. A verdict with no
round takes its 1-based position among the run's verdicts. Ready
comments are not rounds. Each verdict is checked against the cap for its
risk. Risk comes from the run's latest go that carries risk=, else from
the verdict: neither is cap-unverified, and a disagreement is
risk-mismatch. The rounds allowed at a verdict are the factory.md cap
plus the capped to fixing transitions before it, since only the trusted
go makes that transition (issue #105). A round inside that allowance and
over the cap is round-extra-authorized; above it is round-over-cap. The
denominator in the verdict header is the reviewer's claim and is not
read.

model-findings.txt lines:

    TIMESTAMP <owner/name> <ticket> <rule> <detail>

The model checks the spec, not runs, so nothing writes this file yet. A
missing file is reported as none supplied.

Metrics (issue #209, SF-10) come from an orch.db snapshot, not from this
directory: build_metrics opens a backup (lib.state_backup) read-only, so
it writes nothing to it or beside it, and render_metrics prints each
metric beside O4's baseline snapshot. A metric whose source is not in a
snapshot prints as unrecorded(<reason>). A ratio with nothing to divide
prints as -. Job detail keys moved out of the database (lib/job_detail.py,
#653) are read from job-detail/ beside the snapshot; a snapshot copied
without that directory reads those keys as absent. --since and --until
(inclusive, UTC) filter the rows that
carry a time, for the metrics named in WINDOWED_METRICS and the follow-up
list. The rest are lifetime counts:

- rounds per PR: a PR is reviewed once it has a REVISE round
  (ticket_state.review_round) or an approval; its rounds are its REVISE
  rounds plus the approving one
- first-round REVISE and first-pass APPROVE rates: each PR's first acted-on
  verdict, in handled_comments order: a REVISE recorded in review_events,
  or an APPROVE recorded as a ship intent, a ship hold, or a held APPROVE
  a base update displaced (held-base-update review_events). They read verdict
  history only, so a re-entry after handoff or an update-from-main
  re-review does not change them. A held APPROVE stays unhandled until its
  hold clears, so it counts as that PR's latest verdict until then
- PRs capped: capped now, or a capped review_events outcome
- PRs dirty after approval: tickets with an update-from-main job
- duplicate handoffs: duplicate-verdict handled comments
- refused approvals: rejected-approve-* handled comments (#508). A snapshot
  from before #508 has no approve_rule_floor table and prints unrecorded
- BLOCKED stops: tickets in blocked
- tickets succeeded: merged or done; Aut0 counts at handed-off (Ready for
  Review)
- skill reads per job kind (plan, build, fix, review; #505), over done
  and failed jobs, merge-only fixes left out: the share of jobs that read
  the factory-builder or factory-reviewer router and the mean count of
  distinct skill files read, from job_telemetry.skill_reads (paths under
  the deployed skills tree, from file reads and Skill tool calls). The
  Skill tool count is not used. A job with no telemetry row or no
  skill_reads value is counted in skill-reads-unrecorded-<kind> and left
  out of both means; a kind with no recorded job, or a snapshot from
  before the column, prints unrecorded
- tokens per job kind (plan, build, fix, review), over the same jobs:
  uncached input (tokens_in less tokens_cached), cached input and output
  summed from job_telemetry. A job with no telemetry row, tokens_unknown
  set, or a NULL tokens_unknown and no tokens is counted in
  tokens-unmeasured-<kind> and left out of the sums; a
  kind with no measured job, or a snapshot from before tokens_unknown,
  prints unrecorded
- helpers per job: #100's job_telemetry tool counts (Agent and Task) over
  Claude jobs. D25 sets no helper cap, so the max is printed too
- preflight failures: requeued-unstarted and requeued-unreachable
  job events whose reason is one
  lib.remote.preflight raises (PREFLIGHT_FAILURE). An unreachable device
  counts: preflight is a job's first ssh call
- slot-hours lost: telemetry elapsed time of failed and cancelled jobs
- hand-written gos: gos the dispatcher acted on that the feeder did not
  post (feeder_items.go_comment_id), timed by handled_times: a queued,
  answered or deduped plan or build, a go that lifts a cap (queued-fix) or
  resumes a BLOCKED review (queued-blocked-review), and a resumed-<action>
  whose job's evidence names a go as its cause
- submitted-invalid: submitted-invalid job events
- repeat-block and unsatisfiable stops: waiting-max-repeat and
  waiting-max-unsat review_events, timed by handled_times
- review-loop measures read verdict_heads. A PR's cohort is the window
  holding its first verdict. A verdict's round is its review_round, else
  its place in the PR's verdicts. An APPROVE counts once it is a ship
  intent, ship hold or held-base-update. Risk is the review job's
  (jobs.handoff_comment_id), else the PR's latest job's. Line bands read the first verdict's
  changed_lines, stored from the PR's additions plus deletions when the
  verdict names the PR's current head; older rows fall in unknown. A
  snapshot whose verdict_heads has no posted_at prints them unrecorded
- verdicts per merged PR: verdicts of PRs merged in the window
- CI fixes without a log: CI-fix jobs (instruction "CI failed on <head>"
  or the failed check names, "failed: <checks>") whose evidence carries no
  CI log tail
- verdicts on an accepted head: verdicts posted after another verdict on
  the same head, matched as the dispatcher matches a sha prefix, was
  accepted (review_events, ship intent or ship hold), timed by
  handled_times or the hold's held_at
- merged PRs with follow-ups: followup_filings filed or commented on a PR
  merged in the window, with the issue link

render_qa prints the QA section (#794) after the metrics, for the current
snapshot only, from qa_runs rows started in the window with a scope in
QA_SCOPES. Each figure is split by runner: runs by
scope (any state), PASS, FAIL and BLOCKED among reported runs, the median
minutes from started_at to finished_at, FAILs on a head a trusted
reviewer APPROVEd, whatever CI did, and wrong FAILs and wrong PASSes
from the ruling column. A runner with no ruled run, or a snapshot
without the column, prints not ruled. A head with a reported primary
and a reported shootout run is a pair, and each disagreeing pair lists
both QA comment links. A window with no run prints one line.

When the snapshot has model scorecard rows, render_metrics includes
each row's escape_pct: the percent of its shipped tickets whose
lib.post_ship outcome regressed, among those whose outcome settled in
the window (until now when --until is unset). A ticket counts for every
bucket that ran a job on it, whenever that job ran, so a bucket with no
job in the window still gets a row with 0 jobs. Tickets still in their
post-ship watch are left out; a row with none settled prints -.

Release scorecard v1 groups outcomes by project and UTC ISO week. Rates
are fractions of covered outcomes. Verified delivery excludes incomplete
outcomes from the rate while retaining them in the coverage total. For
rounds and cycle_hours, value is the median. Usage coverage counts jobs,
including earlier attempts on outcomes in the window.

The weekly digest's shadow_calibration counts security_scans and
change_classifications rows updated in the window, by status.
critical_high counts scans with a critical or high finding.
both_held, classifier_only and hold_paths_only compare each ticket's
newest ready classification in the window (needs_human_risk) with a
ship_holds row whose reasons include paths. With no such row in the
window the section is left out of the JSON and the text.

This module does not correct, reflect, run blinded evals, or maintain.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Literal, Mapping, NamedTuple, Sequence, assert_never

import lib.epoch as epoch
import lib.post_ship as post_ship
from lib.factory_md import FactoryConfig, load_factory_md
from lib.handoff import STATES, HandoffError, matching_head, parse_comment
from lib.job_detail import load as load_job_detail
from lib.load import Finding
from lib.orch_yml import load_orch_yml
from lib.pricing import resolve_cost, tokens_known
from lib.rule_engine import GRANT_RULES, RULE_NAMES
from lib.schema import AUT0_REPO, EFFORTS, MODEL_TOKEN, routed_effort_applies, routed_slot
from lib.telemetry import owner_job

EventKind = Literal["enter", "comment", "wake", "end"]
RiskName = Literal["low", "high"]

_CHART_PATH = Path(__file__).resolve().parent.parent / "model" / "chart.mmd"
_MMD_NODE = re.compile(r"^\s*(s\d+):\s*([a-z0-9-]+)\s*$")
_MMD_EDGE = re.compile(r"^\s*(s\d+)\s*-->\s*(s\d+)\s*(?::.*)?$")


def load_chart_transitions(path: Path = _CHART_PATH) -> frozenset[tuple[str, str]]:
    """Parse allowed (from_state, to_state) transitions directly from model/chart.mmd."""
    nodes: dict[str, str] = {}
    edges: set[tuple[str, str]] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        node = _MMD_NODE.match(line)
        if node is not None:
            nodes[node.group(1)] = node.group(2)
            continue
        edge = _MMD_EDGE.match(line)
        if edge is not None:
            src, dst = edge.group(1), edge.group(2)
            if src in nodes and dst in nodes:
                edges.add((nodes[src], nodes[dst]))
    return frozenset(edges)


# Parsed directly from model/chart.mmd so chart validation never drifts from the model.
# Minimal checkouts (e.g. self-deploy fixtures copying only bin/ and lib/) skip cleanly.
CHART_TRANSITIONS = load_chart_transitions() if _CHART_PATH.exists() else frozenset()

_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
_VALUE = re.compile(r"^[A-Za-z0-9_.:/-]+$")
_PR = re.compile(r"^[1-9][0-9]*$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TICKET_PATTERN = r"(?:[1-9][0-9]*|[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*)"
_TICKET = re.compile(rf"^{_TICKET_PATTERN}$")
_STATE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TOKEN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FINDING = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) "
    r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+) "
    rf"(?P<ticket>{_TICKET_PATTERN}) "
    r"(?P<rule>[a-z0-9]+(?:-[a-z0-9]+)*)"
    r"(?: (?P<detail>.*))?$"
)

_ROW_KEYS = frozenset({"repo", "ticket", "pr"})
_EVENT_KEYS = {
    "enter": frozenset({"state"}),
    "comment": frozenset({"path"}),
    "wake": frozenset({"role", "reason", "wasted", "handled"}),
    "end": frozenset(),
}
_MESSAGE_KEYS = frozenset({"repo", "pr", "from", "to", "kind"})
_REQUIRED_KEYS = {
    "enter": frozenset({"state"}),
    "comment": frozenset({"path"}),
    "wake": frozenset({"role", "reason"}),
    "end": frozenset(),
}


class EvalError(ValueError):
    """The input directory is not a readable eval bundle."""


@dataclass(frozen=True)
class Wake:
    at: datetime
    repo: str
    ticket: str
    role: str
    reason: str


@dataclass(frozen=True)
class ModelBreak:
    at: datetime
    repo: str
    ticket: str
    rule: str
    detail: str


@dataclass(frozen=True)
class Mismatch:
    repo: str
    ticket: str
    code: str
    detail: str


@dataclass(frozen=True)
class Handoffs:
    repo: str
    week: str
    manual: int
    scripted: int


@dataclass(frozen=True)
class Report:
    runs: int
    skipped_lines: int
    seconds: tuple[tuple[str, int], ...]
    open_states: tuple[tuple[str, str, str], ...]
    wakes: tuple[Wake, ...]
    rounds: tuple[tuple[str, str, int], ...]
    stuck: tuple[tuple[str, str], ...]
    model: tuple[ModelBreak, ...] | None
    mismatches: tuple[Mismatch, ...]
    handoffs: tuple[Handoffs, ...]


@dataclass(frozen=True)
class Unrecorded:
    reason: str


@dataclass(frozen=True)
class NoRatio:
    pass


NO_RATIO = NoRatio()
MetricValue = int | float | Unrecorded | NoRatio
FollowUp = tuple[str, str, str]


@dataclass(frozen=True)
class MetricWindow:
    since: float | None = None
    until: float | None = None
    until_exclusive: bool = False

    def sql(self, column: str) -> tuple[str, tuple[float, ...]]:
        clauses: list[str] = []
        params: list[float] = []
        if self.since is not None:
            clauses.append(f"{column} >= ?")
            params.append(self.since)
        if self.until is not None:
            clauses.append(f"{column} {'<' if self.until_exclusive else '<='} ?")
            params.append(self.until)
        return " AND ".join(clauses) or "1", tuple(params)

    def contains(self, at: float | None) -> bool:
        if at is None:
            return self.since is None and self.until is None
        if self.since is not None and at < self.since:
            return False
        if self.until is None:
            return True
        return at < self.until if self.until_exclusive else at <= self.until

    def text(self) -> str:
        start, end = (
            "-" if at is None else _format_time(datetime.fromtimestamp(at, timezone.utc))
            for at in (self.since, self.until)
        )
        return f"window {start} to {end}"


QA_SCOPES = ("full", "targeted", "smoke")
QA_RESULTS = ("PASS", "FAIL", "BLOCKED", "PARTIAL")
QA_PAIR_EXCLUSIONS = (
    "insufficient-identity",
    "missing-counterpart",
    "mismatched-identity",
    "same-runner",
    "incomplete-result",
    "ambiguous-arms",
)


@dataclass(frozen=True)
class QaRunner:
    name: str
    runs: tuple[int, ...]
    results: tuple[int, ...]
    median_minutes: float | NoRatio
    fail_on_approved: MetricValue
    wrong_fail: int | None
    wrong_pass: int | None


@dataclass(frozen=True)
class QaReported:
    runner: str
    result: str
    link: str


@dataclass(frozen=True)
class QaDisagreement:
    repo: str
    ticket_id: str
    head: str
    primary: QaReported
    shootout: QaReported


@dataclass(frozen=True)
class Qa:
    """agreed and disagreed count only comparable pairs; excluded counts reported rows per QA_PAIR_EXCLUSIONS."""

    runners: tuple[QaRunner, ...]
    agreed: int
    disagreed: tuple[QaDisagreement, ...]
    excluded: tuple[int, ...]

    @property
    def comparable(self) -> int:
        return self.agreed + len(self.disagreed)


@dataclass(frozen=True)
class CauseCount:
    cause: str
    count: int


@dataclass(frozen=True)
class ConflictFileCount:
    path: str
    count: int


@dataclass(frozen=True)
class DecisionBreakdown:
    another_round: int = 0
    overrule: int = 0
    split: int = 0


@dataclass(frozen=True)
class QaRunnerDigest:
    runner: str
    passed: int
    failed: int
    blocked: int
    cancelled: int
    lanes: int = 0
    lane_hours: float = 0.0
    queue_wait_hours: float = 0.0
    partial: int = 0


@dataclass(frozen=True)
class AccountTotals:
    account: str
    jobs: int = 0
    tokens_in: int = 0
    tokens_cached: int = 0
    tokens_out: int = 0
    shadow_usd: float = 0.0


@dataclass(frozen=True)
class SecurityScanDigest:
    total: int = 0
    clean: int = 0
    findings: int = 0
    skipped: int = 0
    failed: int = 0
    critical_high: int = 0


@dataclass(frozen=True)
class ChangeClassificationDigest:
    total: int = 0
    ready: int = 0
    failed: int = 0
    needs_human_risk: int = 0
    needs_human_decision: int = 0
    both_held: int = 0
    classifier_only: int = 0
    hold_paths_only: int = 0


@dataclass(frozen=True)
class ShadowCalibrationDigest:
    security_scans: SecurityScanDigest = SecurityScanDigest()
    change_classifications: ChangeClassificationDigest = ChangeClassificationDigest()


@dataclass(frozen=True)
class WeeklyDigest:
    failure_causes: tuple[CauseCount, ...] = ()
    conflict_files: tuple[ConflictFileCount, ...] = ()
    overruled_reasons: tuple[CauseCount, ...] = ()
    decisions: DecisionBreakdown = DecisionBreakdown()
    qa_by_runner: tuple[QaRunnerDigest, ...] = ()
    account_totals: tuple[AccountTotals, ...] = ()
    shadow_calibration: ShadowCalibrationDigest | None = None


@dataclass(frozen=True)
class ModelScorecardRow:
    role: str
    harness: str
    model: str
    effort: str
    jobs: int
    tickets: int
    r1_approve_pct: float | None
    avg_review_rounds: float | None
    fail_pct: float | None
    median_elapsed_seconds: float | None
    shadow_usd_per_ticket: float | None
    avg_total_tokens: float | None
    exit0_fail_pct: float | None
    escape_pct: float | None = None


@dataclass(frozen=True)
class Metrics:
    values: tuple[tuple[str, MetricValue], ...]
    followups: tuple[FollowUp, ...] | Unrecorded = ()
    window: MetricWindow = MetricWindow()
    qa: Qa | Unrecorded = Qa((), 0, (), (0,) * len(QA_PAIR_EXCLUSIONS))
    weekly_digest: WeeklyDigest = WeeklyDigest()
    model_scorecard: tuple[ModelScorecardRow, ...] = ()
    outcome_work: Mapping[str, object] = field(default_factory=dict)
    release_scorecard: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Built:
    report: Report
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class _Window:
    start: datetime | None
    end: datetime | None

    def contains(self, at: datetime) -> bool:
        if self.start is not None and at < self.start:
            return False
        if self.end is not None and at > self.end:
            return False
        return True

    def clip(self, begin: datetime, finish: datetime) -> int:
        if self.start is not None:
            begin = max(begin, self.start)
        if self.end is not None:
            finish = min(finish, self.end)
        return max(0, int((finish - begin).total_seconds()))


@dataclass
class _Event:
    at: datetime
    repo: str
    ticket: str
    kind: EventKind
    fields: dict[str, str]


@dataclass(frozen=True)
class _Handoff:
    at: datetime
    repo: str


@dataclass(frozen=True)
class _Verdict:
    round: int
    risk: str | None
    go_risk: str | None
    extras: int
    in_window: bool


@dataclass
class _Run:
    repo: str
    ticket: str
    active: bool = False
    seconds: dict[str, int] = field(default_factory=dict)
    open_state: str | None = None
    open_at: datetime | None = None
    last_at: datetime | None = None
    entered: list[str] = field(default_factory=list)
    transitions: list[tuple[str | None, str]] = field(default_factory=list)
    go_risk: str | None = None
    extras: int = 0
    verdicts: list[_Verdict] = field(default_factory=list)
    stuck_comment: bool = False
    seen_handled: set[str] = field(default_factory=set)
    wakes: list[Wake] = field(default_factory=list)


def build_report(
    root: Path,
    *,
    since: str | None = None,
    until: str | None = None,
) -> Built:
    """Read root, measure every run, and report what falls in the window."""
    if not root.is_dir():
        raise EvalError(f"input directory not found: {root}")
    window = _Window(_bound(since, "since"), _bound(until, "until"))
    if window.start is not None and window.end is not None and window.start > window.end:
        raise EvalError("since is after until")

    warnings: list[str] = []
    repos = _load_orch(_top_level(root, "orch.yml"), warnings)
    events, messages, skipped = _load_log(_top_level(root, "dispatcher.log"))
    warnings.extend(f"{fault}; line skipped" for fault in skipped)
    for item in [*events, *messages]:
        if item.repo not in repos:
            raise EvalError(f"{item.repo} is not a project in orch.yml")
    configs = _load_factories(root, {event.repo for event in events}, warnings)
    findings = _load_findings(_top_level(root, "model-findings.txt"), window)
    runs = [run for run in _measure(root, events, window) if run.active]

    scripted = [
        _Handoff(at=event.at, repo=event.repo)
        for event in events
        if event.kind == "comment" and window.contains(event.at)
    ]
    manual = [item for item in messages if window.contains(item.at)]

    return Built(
        report=_assemble(runs, len(skipped), findings, configs, _handoffs(manual, scripted)),
        warnings=tuple(warnings),
    )


def append_message(
    log: Path,
    *,
    repo: str,
    pr: str | None,
    sender: str,
    recipient: str,
    kind: str,
    at: datetime,
) -> None:
    """Append one manual bot-to-bot message line, or raise and write nothing."""
    if _REPO.fullmatch(repo) is None:
        raise EvalError(f"bad repo {repo!r}: expected owner/name")
    if pr is not None and _PR.fullmatch(pr) is None:
        raise EvalError(f"bad pr {pr!r}")
    for name, value in (("from", sender), ("to", recipient), ("kind", kind)):
        if _TOKEN.fullmatch(value) is None:
            raise EvalError(f"bad {name} {value!r}")
    pr_field = "" if pr is None else f" pr={pr}"
    line = f"{_format_time(at)} repo={repo}{pr_field} message from={sender} to={recipient} kind={kind}\n"
    with log.open("ab") as handle:
        handle.write(f"\n{line}".encode("utf-8"))


def render_json(report: Report) -> str:
    return json.dumps(asdict(report), default=_format_time, indent=2) + "\n"


def render(report: Report) -> str:
    """Plain text. Section titles are the F1-14 measures."""
    lines = [
        "weekly eval report",
        f"runs: {report.runs}",
        f"skipped dispatcher.log lines: {report.skipped_lines}",
        "",
    ]
    lines.append("time in each state")
    if not report.seconds:
        lines.append("none")
    else:
        for state, seconds in report.seconds:
            lines.append(f"{state} {seconds}")
    lines.append("")
    lines.append("open states")
    if not report.open_states:
        lines.append("none")
    else:
        for repo, ticket, state in report.open_states:
            lines.append(f"{repo} {ticket} {state}")
    lines.append("")
    lines.append("wasted agent wakes")
    lines.append(f"count: {len(report.wakes)}")
    for wake in report.wakes:
        stamp = _format_time(wake.at)
        lines.append(f"{stamp} {wake.repo} {wake.ticket} {wake.role} {wake.reason}")
    lines.append("")
    lines.append("review rounds per PR")
    if not report.rounds:
        lines.append("none")
    else:
        for repo, ticket, rounds in report.rounds:
            lines.append(f"{repo} {ticket} {rounds}")
    lines.append("")
    lines.append("stuck jobs")
    if not report.stuck:
        lines.append("none")
    else:
        for repo, ticket in report.stuck:
            lines.append(f"{repo} {ticket}")
    lines.append("")
    lines.append("rule breaks the model finds")
    if report.model is None:
        lines.append("none supplied")
    elif not report.model:
        lines.append("none")
    else:
        for item in report.model:
            stamp = _format_time(item.at)
            detail = f" {item.detail}" if item.detail else ""
            lines.append(f"{stamp} {item.repo} {item.ticket} {item.rule}{detail}")
    lines.append("")
    lines.append("chart mismatches")
    if not report.mismatches:
        lines.append("none")
    else:
        for item in report.mismatches:
            if item.detail:
                lines.append(f"{item.repo} {item.ticket} {item.code} {item.detail}")
            else:
                lines.append(f"{item.repo} {item.ticket} {item.code}")
    lines.append("")
    lines.append("bot-to-bot messages vs scripted handoffs")
    if not report.handoffs:
        lines.append("none")
    for item in report.handoffs:
        lines.append(f"{item.repo} {item.week} manual={item.manual} scripted={item.scripted}")
    lines.append("token savings: not measured (no per-message token count in the input)")
    return "\n".join(lines) + "\n"


def _ticket_key(ticket: str) -> tuple[int, int, str]:
    if ticket.isdigit():
        return (0, int(ticket), "")
    return (1, 0, ticket.casefold())


def _run_key(repo: str, ticket: str) -> tuple[str, tuple[int, int, str]]:
    return (repo, _ticket_key(ticket))


def _handoffs(manual: list[_Handoff], scripted: list[_Handoff]) -> tuple[Handoffs, ...]:
    counts: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for column, items in ((0, manual), (1, scripted)):
        for item in items:
            counts[(item.repo, item.at.strftime("%G-W%V"))][column] += 1
    return tuple(
        Handoffs(repo=repo, week=week, manual=pair[0], scripted=pair[1])
        for (repo, week), pair in sorted(counts.items())
    )


def _assemble(
    runs: list[_Run],
    skipped_lines: int,
    findings: list[ModelBreak] | None,
    configs: dict[str, FactoryConfig],
    handoffs: tuple[Handoffs, ...],
) -> Report:
    totals: dict[str, int] = defaultdict(int)
    for run in runs:
        for state, seconds in run.seconds.items():
            totals[state] += seconds
    order = {name: index for index, name in enumerate(STATES)}
    seconds = tuple(
        sorted(
            totals.items(),
            key=lambda item: (item[0] not in order, order.get(item[0], 0), item[0]),
        )
    )
    open_states = tuple(
        sorted(
            (
                (run.repo, run.ticket, run.open_state)
                for run in runs
                if run.open_state is not None
            ),
            key=lambda item: _run_key(item[0], item[1]),
        )
    )
    wakes = tuple(
        sorted(
            (wake for run in runs for wake in run.wakes),
            key=lambda item: (
                item.at,
                *_run_key(item.repo, item.ticket),
                item.role,
                item.reason,
            ),
        )
    )
    rounds = tuple(
        sorted(
            ((run.repo, run.ticket, _rounds(run)) for run in runs),
            key=lambda item: _run_key(item[0], item[1]),
        )
    )
    stuck = tuple(
        sorted(
            ((run.repo, run.ticket) for run in runs if _is_stuck(run)),
            key=lambda item: _run_key(item[0], item[1]),
        )
    )
    mismatches: list[Mismatch] = []
    for run in runs:
        mismatches.extend(_mismatches(run, configs[run.repo]))
    mismatches.sort(
        key=lambda item: (*_run_key(item.repo, item.ticket), item.code, item.detail)
    )
    model = None
    if findings is not None:
        model = tuple(
            sorted(
                findings,
                key=lambda item: (item.at, *_run_key(item.repo, item.ticket), item.rule),
            )
        )
    return Report(
        runs=len(runs),
        skipped_lines=skipped_lines,
        seconds=seconds,
        open_states=open_states,
        wakes=wakes,
        rounds=rounds,
        stuck=stuck,
        model=model,
        mismatches=tuple(mismatches),
        handoffs=handoffs,
    )


def _measure(root: Path, events: list[_Event], window: _Window) -> list[_Run]:
    grouped: dict[tuple[str, str], _Run] = {}
    for event in events:
        key = (event.repo, event.ticket)
        run = grouped.get(key)
        if run is None:
            run = _Run(repo=event.repo, ticket=event.ticket)
            grouped[key] = run
        _apply(root, run, event, window)
    for run in grouped.values():
        if run.open_state is None or run.open_at is None:
            continue
        if window.end is None:
            run.active = True
        elif run.open_at <= window.end:
            _close(run, window.end, window)
        else:
            run.open_state = None
    return list(grouped.values())


def _apply(root: Path, run: _Run, event: _Event, window: _Window) -> None:
    if run.last_at is not None and event.at < run.last_at:
        raise EvalError(f"{run.repo} {run.ticket} goes backwards in dispatcher.log")
    run.last_at = event.at
    in_window = window.contains(event.at)
    if in_window:
        run.active = True
    kind = event.kind
    if kind == "enter":
        _enter(run, event, window, in_window)
        return
    if kind == "comment":
        _comment(root, run, event, in_window)
        return
    if kind == "wake":
        _wake(run, event, in_window)
        return
    if kind == "end":
        _close(run, event.at, window)
        return
    assert_never(kind)


def _enter(run: _Run, event: _Event, window: _Window, in_window: bool) -> None:
    state = event.fields["state"]
    if _STATE.fullmatch(state) is None:
        raise EvalError(f"bad state {state!r}")
    _close(run, event.at, window)
    previous = run.entered[-1] if run.entered else None
    if previous == "capped" and state == "fixing":
        run.extras += 1
    run.entered.append(state)
    run.open_state = state
    run.open_at = event.at
    if in_window:
        run.transitions.append((previous, state))
        run.seconds.setdefault(state, 0)


def _close(run: _Run, at: datetime, window: _Window) -> None:
    if run.open_state is None or run.open_at is None:
        return
    if at < run.open_at:
        raise EvalError(f"bad dwell time for {run.repo} {run.ticket}")
    clipped = window.clip(run.open_at, at)
    if clipped > 0:
        run.active = True
        run.seconds[run.open_state] = run.seconds.get(run.open_state, 0) + clipped
    run.open_state = None
    run.open_at = None


def _comment(root: Path, run: _Run, event: _Event, in_window: bool) -> None:
    path = _safe_path(root, event.fields["path"])
    if not path.is_file():
        raise EvalError(f"comment not found: {event.fields['path']}")
    try:
        handoff = parse_comment(path.read_text(encoding="utf-8"))
    except HandoffError as exc:
        raise EvalError(f"{event.fields['path']}: {exc}") from exc
    fields = handoff.as_dict()
    if fields["kind"] == "go" and "risk" in fields:
        run.go_risk = _risk(fields["risk"])
    if fields["kind"] == "verdict":
        number = len(run.verdicts) + 1
        if "round" in fields:
            number = int(fields["round"].split("/", 1)[0])
        run.verdicts.append(
            _Verdict(
                round=number,
                risk=_risk(fields["risk"]) if "risk" in fields else None,
                go_risk=run.go_risk,
                extras=run.extras,
                in_window=in_window,
            )
        )
    if fields["kind"] == "stuck" and in_window:
        run.stuck_comment = True


def _wake(run: _Run, event: _Event, in_window: bool) -> None:
    role = event.fields["role"]
    reason = event.fields["reason"]
    if _TOKEN.fullmatch(role) is None or _TOKEN.fullmatch(reason) is None:
        raise EvalError(f"bad wake for {run.repo} {run.ticket}")
    handled = event.fields.get("handled")
    if handled is not None and _TOKEN.fullmatch(handled) is None:
        raise EvalError(f"bad handled id for {run.repo} {run.ticket}")
    wasted_flag = event.fields.get("wasted")
    if wasted_flag is not None and wasted_flag != "yes":
        raise EvalError(f"bad wasted flag for {run.repo} {run.ticket}")
    repeated = handled is not None and handled in run.seen_handled
    if handled is not None:
        run.seen_handled.add(handled)
    if not in_window:
        return
    if wasted_flag == "yes" or reason == "nobody" or repeated:
        run.wakes.append(
            Wake(at=event.at, repo=run.repo, ticket=run.ticket, role=role, reason=reason)
        )


def _rounds(run: _Run) -> int:
    return max((item.round for item in run.verdicts if item.in_window), default=0)


def _is_stuck(run: _Run) -> bool:
    return run.stuck_comment or "stuck" in run.seconds or run.open_state == "stuck"


def _mismatches(run: _Run, config: FactoryConfig) -> list[Mismatch]:
    found: list[Mismatch] = []
    for previous, state in run.transitions:
        if state not in STATES:
            found.append(Mismatch(run.repo, run.ticket, "unknown-state", state))
        # A merge seen in any state ends the ticket (#108).
        if (
            previous is not None
            and (previous, state) not in CHART_TRANSITIONS
            and state != "merged"
        ):
            found.append(
                Mismatch(run.repo, run.ticket, "illegal-transition", f"{previous} {state}")
            )
    if any(state == "post-merge" for _previous, state in run.transitions):
        found.append(Mismatch(run.repo, run.ticket, "post-merge-in-phase-1", ""))
    if run.stuck_comment and "stuck" not in run.entered:
        found.append(Mismatch(run.repo, run.ticket, "stuck-comment-without-state", ""))
    found.extend(_cap_mismatches(run, config))
    return found


def _cap_mismatches(run: _Run, config: FactoryConfig) -> list[Mismatch]:
    found: list[Mismatch] = []
    for item in run.verdicts:
        if not item.in_window:
            continue
        risk = item.go_risk or item.risk
        if risk is None:
            found.append(Mismatch(run.repo, run.ticket, "cap-unverified", str(item.round)))
            continue
        if item.go_risk is not None and item.risk is not None and item.go_risk != item.risk:
            found.append(
                Mismatch(run.repo, run.ticket, "risk-mismatch", f"{item.go_risk} {item.risk}")
            )
        cap = _round_cap(config, _risk(risk))
        if item.round > cap + item.extras:
            found.append(
                Mismatch(
                    run.repo,
                    run.ticket,
                    "round-over-cap",
                    f"{risk} {item.round} {cap + item.extras}",
                )
            )
        elif item.round > cap:
            found.append(
                Mismatch(
                    run.repo,
                    run.ticket,
                    "round-extra-authorized",
                    f"{risk} {item.round} {cap}",
                )
            )
    return found


def _risk(value: str) -> RiskName:
    if value == "low":
        return "low"
    if value == "high":
        return "high"
    raise EvalError(f"bad risk {value!r}")


def _round_cap(config: FactoryConfig, risk: RiskName) -> int:
    if risk == "low":
        return config.rounds_low
    if risk == "high":
        return config.rounds_high
    assert_never(risk)


def _top_level(root: Path, name: str) -> Path:
    path = root / name
    if not _inside(root, path):
        raise EvalError(f"{name} leaves the input directory")
    return path


def _load_orch(path: Path, warnings: list[str]) -> set[str]:
    config, findings = load_orch_yml(path)
    _raise_errors(path, findings)
    warnings.extend(_warning_lines(path, findings))
    if config is None:
        raise EvalError(f"{path}: invalid orch.yml")
    return {project.repo for project in config.projects}


def _load_factories(
    root: Path,
    repos: set[str],
    warnings: list[str],
) -> dict[str, FactoryConfig]:
    configs: dict[str, FactoryConfig] = {}
    for repo in sorted(repos):
        path = root / "projects" / Path(repo) / "factory.md"
        if not _inside(root, path):
            raise EvalError(f"factory.md leaves the input directory: {repo}")
        config, findings = load_factory_md(path)
        _raise_errors(path, findings)
        warnings.extend(_warning_lines(path, findings))
        if config is None:
            raise EvalError(f"{path}: invalid factory.md")
        configs[repo] = config
    return configs


def _raise_errors(path: Path, findings: list[Finding]) -> None:
    for finding in findings:
        if finding.severity == "error":
            raise EvalError(finding.format(str(path)))


def _warning_lines(path: Path, findings: list[Finding]) -> list[str]:
    return [
        finding.format(str(path))
        for finding in findings
        if finding.severity == "warning"
    ]


def _load_log(path: Path) -> tuple[list[_Event], list[_Handoff], list[str]]:
    if not path.is_file():
        raise EvalError("dispatcher.log not found")
    events: list[_Event] = []
    messages: list[_Handoff] = []
    skipped: list[str] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            parsed = _parse_log_line(raw, number)
        except EvalError as fault:
            skipped.append(str(fault))
            continue
        if isinstance(parsed, _Event):
            events.append(parsed)
        elif isinstance(parsed, _Handoff):
            messages.append(parsed)
    return events, messages, skipped


def _parse_message(at: datetime, fields: dict[str, str], where: str) -> _Handoff:
    for key in fields:
        if key not in _MESSAGE_KEYS:
            raise EvalError(f"{where}: unknown key {key!r}")
    for key in ("repo", "from", "to"):
        if key not in fields:
            raise EvalError(f"{where}: missing {key}")
    if _REPO.fullmatch(fields["repo"]) is None:
        raise EvalError(f"{where}: bad repo")
    if "pr" in fields and _PR.fullmatch(fields["pr"]) is None:
        raise EvalError(f"{where}: bad pr")
    for key in ("from", "to", "kind"):
        if key in fields and _TOKEN.fullmatch(fields[key]) is None:
            raise EvalError(f"{where}: bad {key}")
    return _Handoff(at=at, repo=fields["repo"])


def _parse_log_line(raw: str, number: int) -> _Event | _Handoff | None:
    if raw.strip() == "":
        return None
    parts = raw.split()
    where = f"dispatcher.log:{number}"
    if _TIME.fullmatch(parts[0]) is None:
        raise EvalError(f"{where}: bad timestamp")
    fields: dict[str, str] = {}
    bare: list[str] = []
    for token in parts[1:]:
        if "=" in token:
            key, value = token.split("=", 1)
            if _KEY.fullmatch(key) is None or _VALUE.fullmatch(value) is None:
                raise EvalError(f"{where}: bad attribute {token!r}")
            if key in fields:
                raise EvalError(f"{where}: duplicate key {key!r}")
            fields[key] = value
        else:
            bare.append(token)
    if len(bare) != 1:
        raise EvalError(f"{where}: expected one event")
    if bare[0] == "message":
        return _parse_message(_parse_time(parts[0], where), fields, where)
    kind = _event_kind(bare[0], number)
    allowed = _EVENT_KEYS[kind] | _ROW_KEYS
    for key in fields:
        if key not in allowed:
            raise EvalError(f"{where}: unknown key {key!r}")
    if "repo" not in fields or "ticket" not in fields:
        raise EvalError(f"{where}: missing repo or ticket")
    if _TICKET.fullmatch(fields["ticket"]) is None:
        raise EvalError(f"{where}: bad ticket")
    if "pr" in fields and _PR.fullmatch(fields["pr"]) is None:
        raise EvalError(f"{where}: bad pr")
    missing = _REQUIRED_KEYS[kind] - set(fields)
    if missing:
        name = sorted(missing)[0]
        raise EvalError(f"{where}: missing {name}")
    return _Event(
        at=_parse_time(parts[0], where),
        repo=fields["repo"],
        ticket=fields["ticket"],
        kind=kind,
        fields=fields,
    )


def _event_kind(value: str, number: int) -> EventKind:
    if value == "enter":
        return "enter"
    if value == "comment":
        return "comment"
    if value == "wake":
        return "wake"
    if value == "end":
        return "end"
    raise EvalError(f"dispatcher.log:{number}: unknown event {value!r}")


def _load_findings(path: Path, window: _Window) -> list[ModelBreak] | None:
    if not path.exists():
        return None
    if not path.is_file():
        raise EvalError("model-findings.txt is not a file")
    found: list[ModelBreak] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if raw.strip() == "":
            continue
        where = f"model-findings.txt:{number}"
        match = _FINDING.fullmatch(raw.strip())
        if match is None:
            raise EvalError(f"{where}: bad finding")
        at = _parse_time(match.group("ts"), where)
        if not window.contains(at):
            continue
        found.append(
            ModelBreak(
                at=at,
                repo=match.group("repo"),
                ticket=match.group("ticket"),
                rule=match.group("rule"),
                detail=match.group("detail") or "",
            )
        )
    return found


def _inside(root: Path, path: Path) -> bool:
    resolved = path.resolve()
    root_resolved = root.resolve()
    return resolved == root_resolved or root_resolved in resolved.parents


def _safe_path(root: Path, raw: str) -> Path:
    if raw.startswith("/") or "\\" in raw:
        raise EvalError(f"comment path leaves the input directory: {raw}")
    parts = Path(raw).parts
    if any(part in ("..", "") for part in parts):
        raise EvalError(f"comment path leaves the input directory: {raw}")
    path = root.joinpath(*parts)
    if not _inside(root, path):
        raise EvalError(f"comment path leaves the input directory: {raw}")
    return path


def _bound(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    if _TIME.fullmatch(value) is None:
        raise EvalError(f"bad {name}")
    return _parse_time(value, name)


def _parse_time(value: str, where: str) -> datetime:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise EvalError(f"{where}: bad timestamp {value!r}") from None
    return parsed.replace(tzinfo=timezone.utc)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


APPROVED_STATES = (
    "awaiting-ok",
    "ship",
    "merge-queue",
    "updating",
    "handed-off",
    "merged",
    "done",
)
PREFLIGHT_FAILURE = re.compile(
    r"\S+ is unreachable over ssh \(|missing under bash -lc on "
    r"|bash not found on |preflight on \S+ exited "
)
REVISE_OUTCOMES = ("queued-review-fix", "answered-fix", "capped-review")
HELPER_TOOLS = ("Agent", "Task")
SKILL_KINDS = ("plan", "build", "fix", "review")
SKILL_METRICS = ("router-read-share", "skill-files-per-job", "skill-reads-unrecorded")
TOKEN_SUMS = ("tokens-input", "tokens-cached", "tokens-output")
TOKEN_METRICS = (*TOKEN_SUMS, "tokens-unmeasured")
ROUTER_SKILLS = frozenset({"factory/factory-builder/SKILL.md", "factory/factory-reviewer/SKILL.md"})
GO_OUTCOMES = (
    *(
        f"{verb}-{action}"
        for verb in ("queued", "answered", "deduped")
        for action in ("plan", "build")
    ),
    "queued-fix",
    "queued-blocked-review",
)
GO_CAUSES = ("go", "extra-round")
HELD_APPROVE_OUTCOME = "held-base-update"
LINE_BANDS: tuple[tuple[str, int, int | None], ...] = (
    ("under-150", 0, 150),
    ("150-399", 150, 400),
    ("400-799", 400, 800),
    ("800-plus", 800, None),
)
PLAN_MODES: tuple[str, ...] = ("none", "light", "full")
_STOP_NAMES = (
    "hand-written-gos",
    "submitted-invalid",
    "repeat-block-stops",
    "unsatisfiable-stops",
)
_OPERATIONAL_METRICS = (
    "poll-errors",
    "stuck-jobs",
    "failed-jobs",
    "ci-reruns",
    "cycle-time-p50-hours",
    "cycle-time-p90-hours",
    "max-interventions",
    "wasted-wakes",
    "productive-cost-usd",
    "wasted-cost-usd",
    "estimated-cost-usd",
)
_ENGINE_METRICS = (
    "engine-grants-total",
    "engine-escalations-total",
    *(f"engine-grants-{rule}" for rule in GRANT_RULES),
    *(f"engine-escalations-{rule}" for rule in RULE_NAMES),
)
_NON_LOOP_METRICS = frozenset((*_STOP_NAMES, *_OPERATIONAL_METRICS, *_ENGINE_METRICS))
WINDOWED_METRICS = (
    *_STOP_NAMES,
    "approved-by-round-2-share",
    "verdicts-per-merged-pr",
    "first-round-approve-rate-high-risk",
    *(f"first-round-approve-rate-lines-{band}" for band, _low, _high in LINE_BANDS),
    "first-round-approve-rate-lines-unknown",
    *(f"first-round-approve-rate-plan-{mode}" for mode in PLAN_MODES),
    "ci-fix-without-log",
    "verdicts-on-accepted-head",
    *_OPERATIONAL_METRICS,
    *_ENGINE_METRICS,
)


def metric_window(since: str | None, until: str | None, *, until_exclusive: bool = False) -> MetricWindow:
    return MetricWindow(
        *(
            None if bound is None else bound.timestamp()
            for bound in (_bound(since, "--since"), _bound(until, "--until"))
        ),
        until_exclusive=until_exclusive,
    )


def open_snapshot(db: Path) -> sqlite3.Connection:
    if not db.is_file():
        raise EvalError(f"database not found: {db}")
    try:
        with open(db, "rb") as handle:
            magic = handle.read(2)
    except OSError as exc:
        raise EvalError(f"{db}: {exc}") from exc
    if magic == b"\x1f\x8b":
        raise EvalError(f"{db} is gzip-compressed; decompress it first: gunzip -k {db}")
    try:
        return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise EvalError(f"{db}: {exc}") from exc


def build_metrics(db: Path, *, since: str | None = None, until: str | None = None) -> Metrics:
    from lib.report_measures import outcome_work

    window = metric_window(since, until)
    connection = open_snapshot(db)
    try:
        directory = db.resolve().parent
        connection.create_function(
            "job_detail",
            2,
            lambda job_id, detail: load_job_detail(directory, str(job_id), detail),
            deterministic=True,
        )
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        work = outcome_work(connection, window)
        return Metrics(
            values=_metric_values(connection, tables, window),
            followups=_followups(connection, tables, window),
            window=window,
            qa=_qa(connection, tables, window),
            weekly_digest=_weekly_digest(connection, window),
            model_scorecard=_model_scorecard(connection, tables, window),
            outcome_work=work,
            release_scorecard=_release_scorecard(connection, window, work["outcomes"]),
        )
    except sqlite3.DatabaseError as exc:
        raise EvalError(f"{db} is not a readable SQLite database: {exc}") from exc
    finally:
        connection.close()


def render_metrics(current: Metrics, baseline: Metrics | None = None) -> str:
    base = dict(baseline.values) if baseline is not None else None
    lines = [
        "eval metrics",
        current.window.text(),
        f"windowed {' '.join(WINDOWED_METRICS)}",
        "metric current baseline" if base is not None else "metric current",
    ]
    for name, value in current.values:
        if base is not None:
            lines.append(f"{name} {_metric_text(value)} {_metric_text(base[name])}")
        else:
            lines.append(f"{name} {_metric_text(value)}")
    lines.append("merged PRs with follow-ups")
    if isinstance(current.followups, Unrecorded):
        lines.append(_metric_text(current.followups))
    else:
        lines.extend(" ".join(row) for row in current.followups)
        if not current.followups:
            lines.append("none")
    shadow = current.weekly_digest.shadow_calibration
    if shadow is not None:
        lines.append("shadow calibration")
        for name, counts in asdict(shadow).items():
            lines.append(" ".join([name, *(f"{key}={value}" for key, value in counts.items())]))
    if current.model_scorecard:
        lines.append("model scorecard escape_pct")
        lines.extend(
            f"{row.role} {row.harness} {row.model} {row.effort} {'-' if row.escape_pct is None else row.escape_pct}"
            for row in current.model_scorecard
        )
    if current.outcome_work.get("groups"):
        lines.append("work per delivered outcome")
        for group in current.outcome_work["groups"]:
            lines.append(
                f"{group['project']} {group['work_type']} delivered {group['delivered']} "
                f"incomplete {group['incomplete']} abandoned {group['abandoned']} "
                f"attempts-per-outcome {_none_text(group['attempts_per_outcome'])} "
                "first-decision " + " ".join(f"{k}={v}" for k, v in group["first_decision"].items())
            )
            lines.extend(
                f"  {name} measured {group[name]['measured']} missing {group[name]['missing']} "
                f"p50 {_none_text(group[name]['p50'])} p90 {_none_text(group[name]['p90'])}"
                for name in ("rounds", "retries", "active_seconds", "queue_seconds")
            )
    if current.release_scorecard.get("rows"):
        lines.append(f"release scorecard v{current.release_scorecard['version']}")
        lines.extend(_release_line(row) for row in current.release_scorecard["rows"])
    if baseline is not None:
        for row in _scorecard_comparison(current, baseline):
            sample = row["sample"]
            lines.append(
                f"release scorecard delta {row['project']} {row['assessment']} "
                f"current outcomes {sample['current']['outcomes']} settled {sample['current']['settled']} "
                f"baseline outcomes {sample['baseline']['outcomes']} settled {sample['baseline']['settled']} "
                + " ".join(f"{key} {_none_text(value)}" for key, value in row["delta"].items())
            )
    return "\n".join(lines) + "\n"


def _metric_json_value(value: MetricValue) -> object:
    if isinstance(value, Unrecorded):
        return {"unrecorded": value.reason}
    if isinstance(value, NoRatio):
        return None
    if isinstance(value, float):
        return round(value, 4)
    return value


def _metrics_payload(metrics: Metrics) -> dict[str, object]:
    qa_payload: object
    if isinstance(metrics.qa, Unrecorded):
        qa_payload = {"unrecorded": metrics.qa.reason}
    else:
        qa_payload = {
            "runners": [
                {
                    "name": r.name,
                    "runs": dict(zip(QA_SCOPES, r.runs)),
                    "results": dict(zip(QA_RESULTS, r.results)),
                    "median_minutes": _metric_json_value(r.median_minutes),
                    "fail_on_approved": _metric_json_value(r.fail_on_approved),
                    "wrong_fail": r.wrong_fail,
                    "wrong_pass": r.wrong_pass,
                }
                for r in metrics.qa.runners
            ],
            "comparable": metrics.qa.comparable,
            "agreed": metrics.qa.agreed,
            "disagreed": [asdict(row) for row in metrics.qa.disagreed],
            "excluded": dict(zip(QA_PAIR_EXCLUSIONS, metrics.qa.excluded)),
        }
    return {
        "window": {
            "since": None
            if metrics.window.since is None
            else _format_time(datetime.fromtimestamp(metrics.window.since, timezone.utc)),
            "until": None
            if metrics.window.until is None
            else _format_time(datetime.fromtimestamp(metrics.window.until, timezone.utc)),
        },
        "windowed_metrics": list(WINDOWED_METRICS),
        "metrics": {name: _metric_json_value(val) for name, val in metrics.values},
        "followups": (
            {"unrecorded": metrics.followups.reason}
            if isinstance(metrics.followups, Unrecorded)
            else [
                {"repo": repo, "ticket_id": ticket_id, "url": url}
                for repo, ticket_id, url in metrics.followups
            ]
        ),
        "qa": qa_payload,
        "weekly_digest": {
            key: value for key, value in asdict(metrics.weekly_digest).items()
            if not (key == "shadow_calibration" and value is None)
        },
        "model_scorecard": [asdict(row) for row in metrics.model_scorecard],
        "outcome_work": dict(metrics.outcome_work),
        "release_scorecard": dict(metrics.release_scorecard),
    }


def render_metrics_json(current: Metrics, baseline: Metrics | None = None) -> str:
    payload = _metrics_payload(current)
    if baseline is not None:
        payload["baseline"] = _metrics_payload(baseline)
        payload["release_scorecard"] = {
            **current.release_scorecard,
            "comparison": _scorecard_comparison(current, baseline),
        }
    return json.dumps(payload, indent=2) + "\n"


def render_qa(metrics: Metrics) -> str:
    qa = metrics.qa
    if isinstance(qa, Unrecorded):
        return f"qa {_metric_text(qa)}\n"
    if not qa.runners:
        return "qa no runs in the window\n"
    lines = ["qa by runner", metrics.window.text()]
    for runner in qa.runners:
        lines += [
            f"runner {runner.name}",
            "runs " + " ".join(f"{scope} {count}" for scope, count in zip(QA_SCOPES, runner.runs)),
            "results "
            + " ".join(f"{result} {count}" for result, count in zip(QA_RESULTS, runner.results)),
            f"median-minutes {_metric_text(runner.median_minutes)}",
            f"fail-on-approved-head {_metric_text(runner.fail_on_approved)}",
            f"wrong-fail {_ruled_text(runner.wrong_fail)}",
            f"wrong-pass {_ruled_text(runner.wrong_pass)}",
        ]
    lines.append(f"qa pairs comparable {qa.comparable} agreed {qa.agreed} disagreed {len(qa.disagreed)}")
    lines.append(
        "qa pairs excluded "
        + " ".join(f"{reason} {count}" for reason, count in zip(QA_PAIR_EXCLUSIONS, qa.excluded))
    )
    lines.extend(
        f"disagreed {row.repo} {row.ticket_id} {row.head[:12]} "
        f"{row.primary.runner} {row.primary.result} {row.primary.link} "
        f"{row.shootout.runner} {row.shootout.result} {row.shootout.link}"
        for row in qa.disagreed
    )
    return "\n".join(lines) + "\n"


def _none_text(value: object) -> str:
    return "-" if value is None else str(value)


def _ruled_text(value: int | None) -> str:
    return "not ruled" if value is None else str(value)


def _metric_text(value: MetricValue) -> str:
    if isinstance(value, Unrecorded):
        return f"unrecorded({value.reason})"
    if isinstance(value, NoRatio):
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def _missing(table: str) -> Unrecorded:
    return Unrecorded(f"no-{table}-table")


def _metric_values(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
) -> tuple[tuple[str, MetricValue], ...]:
    review_values = _review_metrics(connection, tables)
    values: list[tuple[str, MetricValue]] = list(review_values)
    capped = _capped(connection, tables)
    reviewed = dict(review_values).get("prs-reviewed")
    cap_rate: MetricValue
    if isinstance(capped, Unrecorded):
        cap_rate = capped
    elif isinstance(reviewed, Unrecorded):
        cap_rate = reviewed
    elif isinstance(capped, int) and isinstance(reviewed, int):
        cap_rate = _ratio(capped, reviewed)
    else:
        cap_rate = NO_RATIO
    values.append(("prs-capped", capped))
    values.append(("cap-rate", cap_rate))
    dirty_clause, dirty_bounds = window.sql("created_at")
    values.append(
        (
            "prs-dirty-after-approval",
            _scalar(
                connection,
                tables,
                ("jobs",),
                "SELECT COUNT(*) FROM (SELECT DISTINCT lower(repo), ticket_id FROM jobs "
                f"WHERE action = 'update-from-main' AND {dirty_clause})",
                dirty_bounds,
            ),
        )
    )
    values.append(
        (
            "duplicate-handoffs",
            _scalar(
                connection,
                tables,
                ("handled_comments",),
                "SELECT COUNT(*) FROM handled_comments WHERE outcome = 'duplicate-verdict'",
            ),
        )
    )
    values.append(
        (
            "refused-approvals",
            _scalar(
                connection,
                tables,
                ("handled_comments", "approve_rule_floor"),
                "SELECT COUNT(*) FROM handled_comments WHERE outcome LIKE 'rejected-approve-%'",
            ),
        )
    )
    values.append(
        (
            "blocked-stops",
            _scalar(
                connection,
                tables,
                ("ticket_state",),
                "SELECT COUNT(*) FROM ticket_state WHERE workflow_state = 'blocked'",
            ),
        )
    )
    values.append(
        (
            "tickets-succeeded",
            _scalar(
                connection,
                tables,
                ("ticket_state",),
                "SELECT COUNT(*) FROM ticket_state WHERE workflow_state IN ('merged', 'done') "
                "OR (lower(repo) = ? AND workflow_state = 'handed-off')",
                (AUT0_REPO,),
            ),
        )
    )
    values.extend(_skill_read_metrics(connection, tables, window))
    values.extend(_token_metrics(connection, tables, window))
    values.extend(_tool_metrics(connection, tables, window))
    values.append(("preflight-failures", _preflight_failures(connection, tables, window)))
    lost_clause, lost_bounds = window.sql("j.created_at")
    lost_owner = owner_job(_columns(connection, "job_telemetry"), "t")
    lost = _scalar(
        connection,
        tables,
        ("jobs", "job_telemetry"),
        "SELECT COALESCE(SUM(t.elapsed_seconds), 0) FROM job_telemetry t "
        f"JOIN jobs j ON j.id = {lost_owner} WHERE j.state IN ('failed', 'cancelled') AND {lost_clause}",
        lost_bounds,
    )
    values.append(("slot-hours-lost", lost if isinstance(lost, Unrecorded) else lost / 3600))
    values.extend(_stop_metrics(connection, tables, window))
    values.extend(_loop_metrics(connection, tables, window))
    values.extend(_operational_metrics(connection, tables, window))
    values.extend(_engine_decision_metrics(connection, tables, window))
    return tuple(values)


def _scalar(
    connection: sqlite3.Connection,
    tables: set[str],
    needs: tuple[str, ...],
    query: str,
    params: tuple[object, ...] = (),
) -> MetricValue:
    for table in needs:
        if table not in tables:
            return _missing(table)
    return connection.execute(query, params).fetchone()[0]


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


_HANDOFF_FAILURES = {"submitted-invalid", "pre-ready-failed", "local-gate-failed"}
_RUN_CAUSE_PRIORITY = (
    "timed-out", "wall-clock", "usage-limit", "provider-outage", "signed-out", "link-drop", "device-lost",
    "device-unreachable", "failed-unstarted", "requeued-unstarted", "requeued-early-exit",
    "released-unstarted", "preflight-lagging", "lag-blocked",
    "qa-no-plan", "run-died", "dead", "link-drop-budget-spent", "qa-no-retry",
)
RUN_FAILURE_EVENTS = (*_RUN_CAUSE_PRIORITY, *_HANDOFF_FAILURES)
_REQUEUE_CAUSES = {
    "requeued-signed-out": "signed-out",
    "requeued-usage-limit": "usage-limit",
    "requeued-provider-outage": "provider-outage",
    "requeued-unreachable": "device-unreachable",
    "requeued-link-drop": "link-drop",
    "requeued-lagging": "preflight-lagging",
}


def _digest_label(raw: str | None) -> str:
    text = re.sub(
        r"^handoff\s+\S+:\s*(?:at [0-9a-f]{7,40}:\s*)?", "", (raw or "").strip(), flags=re.I,
    )
    text = re.sub(r"(?i)\bcomment(?:_id)?[ =:#]+\d+\b", "comment", text)
    text = re.sub(r"#\d+\b", "#<n>", text)
    text = re.sub(r"(?i)\b(PR\s+)\d+\b", r"\1#<n>", text)
    text = re.sub(r"(?i)\b[0-9a-f]{7,40}\b", "<sha>", text)
    text = re.sub(
        r"(?i)\b\d+(?:\.\d+)?\s*(?:ms|s(?:ec(?:ond)?s?)?|m(?:in(?:ute)?s?)?|h(?:ours?)?)\b",
        "<duration>", text,
    )
    return " ".join(text.split())


def _listed_files(detail: str | None) -> set[str]:
    match = re.search(r"\bfiles:\s*([^\n]*)", detail or "", re.I)
    return {part.strip() for part in match[1].split(",") if part.strip()} if match else set()


def _job_conflicts(raw: str | None) -> set[str]:
    try:
        detail = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return set()
    if not isinstance(detail, dict):
        return set()
    rebase = detail.get("rebase")
    groups = [detail.get("conflict_files"), rebase.get("overlap") if isinstance(rebase, dict) else None]
    return {
        path for group in groups if isinstance(group, list)
        for path in group if isinstance(path, str) and path
    }


def _digest_stop_option(raw_options: str | None, choice: str) -> str | None:
    try:
        options = json.loads(raw_options or "[]")
    except (TypeError, ValueError):
        return None
    if options not in (
        ["Another round", "Overrule the finding", "Split"],
        ["Change the criterion", "Fix round", "Split"],
    ):
        return None
    for option in options:
        if re.match(rf"{option}(?=\W|_|$)", choice, re.I):
            return option
    return None


def _digest_rows(
    db: sqlite3.Connection, table: str, names: str, stamp: str, window: MetricWindow
) -> Iterator[tuple]:
    epoch.register(db)
    columns = _columns(db, table)
    if stamp not in columns:
        return
    fields = ", ".join(name if name in columns else "NULL" for name in names.split())
    clause, bounds = window.sql(epoch.sql(stamp))
    yield from db.execute(f"SELECT {fields} FROM {table} WHERE {clause}", bounds)


def _placed_accounts(db: sqlite3.Connection) -> dict[str, str]:
    epoch.register(db)
    accounts = {}
    for table in ("device_slots", "account_placements"):
        columns = _columns(db, table)
        if {"job_id", "account"} <= columns:
            order = f"{epoch.sql('placed_at')}, rowid" if "placed_at" in columns else "rowid"
            accounts.update(db.execute(
                f"SELECT job_id, account FROM {table} WHERE account != '' ORDER BY {order}"
            ))
    return accounts


class _FailureEvent(NamedTuple):
    kind: str
    detail: str | None
    at: float | None


class _FailedJob(NamedTuple):
    finished: float | None
    created: float | None
    reason: str | None


def _failed_jobs(db: sqlite3.Connection) -> dict[str, _FailedJob]:
    epoch.register(db)
    jobs = _columns(db, "jobs")
    if not {"id", "state"} <= jobs:
        return {}
    finished = epoch.sql("j.finished_at") if "finished_at" in jobs else "NULL"
    created = epoch.sql("j.created_at") if "created_at" in jobs else "NULL"
    columns = _columns(db, "job_telemetry")
    join = "LEFT JOIN job_telemetry t ON t.job_id = j.id" if {"job_id", "exit_reason"} <= columns else ""
    reason = "t.exit_reason" if join else "NULL"
    return {
        job: _FailedJob(done, start, why)
        for job, done, start, why in db.execute(
            f"SELECT j.id, {finished}, {created}, {reason} FROM jobs j {join} WHERE j.state = 'failed'"
        )
    }


def _run_failures(
    events: list[_FailureEvent], failed: _FailedJob | None,
) -> Iterator[tuple[str, float | None]]:
    by_kind: dict[str, _FailureEvent] = {}
    for event in events:
        by_kind.setdefault(event.kind, event)
        if event.kind in _HANDOFF_FAILURES:
            detail = _digest_label(event.detail)
            detail = re.sub(r"\bround=\S+ is not \d+(?:/\d+)?\b", "round mismatch", detail)
            yield (f"{event.kind}: {detail}" if detail else event.kind), event.at

    has_handoff_failure = not _HANDOFF_FAILURES.isdisjoint(by_kind)
    for kind in _RUN_CAUSE_PRIORITY:
        if kind not in by_kind or (kind == "qa-no-retry" and has_handoff_failure):
            continue
        event = by_kind[kind]
        label = kind
        if kind == "run-died" and event.detail:
            reason = re.sub(r"^orch job run's command on [^:]+: ", "", event.detail)
            reason = re.sub(r"^worker gone on \S+ without", "worker gone without", reason)
            label = f"{kind}: {_digest_label(reason)}"
        yield label, event.at
        return

    if failed is None or has_handoff_failure:
        return
    exit_event = by_kind.get("run-exited")
    at = failed.finished
    if at is None:
        at = exit_event.at if exit_event is not None else failed.created
    reason = _digest_label(failed.reason)
    if reason.startswith("wall-clock ("):
        reason = "wall-clock"
    yield reason or ("run-exited" if exit_event else "failed-unknown"), at


def _failure_causes(db: sqlite3.Connection, window: MetricWindow) -> Counter[str]:
    failed = _failed_jobs(db)
    counts = Counter()

    def count(run: list[_FailureEvent], fallback: _FailedJob | None = None) -> None:
        counts.update(label for label, at in _run_failures(run, fallback) if window.contains(at))

    columns = _columns(db, "job_events")
    if {"event", "recorded_at"} <= columns:
        job_column = "job_id" if "job_id" in columns else "NULL"
        detail = "detail" if "detail" in columns else "NULL"
        kinds = (*RUN_FAILURE_EVENTS, "run-exited")
        marks = ", ".join("?" for _ in kinds)
        rows = db.execute(
            f"""SELECT {job_column} AS job, event, {detail}, recorded_at FROM job_events
                WHERE event IN ({marks}) OR event GLOB 'requeued*' OR event GLOB 'released-*'
                ORDER BY job, rowid""", kinds,
        )
        previous_job = None
        run: list[_FailureEvent] = []
        for job, kind, reason, at in rows:
            if previous_job != job or job is None:
                count(run, failed.pop(previous_job, None))
                run = []
                previous_job = job
            if kind in ("run-died", "run-exited") and any(e.kind in ("run-died", "run-exited") for e in run):
                count(run)
                run = []
            cause = _REQUEUE_CAUSES.get(kind, kind)
            if cause in kinds:
                run.append(_FailureEvent(cause, reason, epoch.cell(at)))
            if kind.startswith(("requeued", "released-")):
                count(run)
                run = []
        count(run, failed.pop(previous_job, None))
    for fallback in failed.values():
        count([], fallback)
    return counts


def _account_totals(db: sqlite3.Connection, window: MetricWindow) -> tuple[AccountTotals, ...]:
    epoch.register(db)
    jobs = _columns(db, "jobs")
    if not {"created_at", "id"} <= jobs:
        return ()
    columns = _columns(db, "job_telemetry")
    join = f"LEFT JOIN job_telemetry t ON {owner_job(columns, 't')} = j.id" if "job_id" in columns else ""
    own = "t.job_id IS NULL OR t.job_id = j.id" if join else "1"
    fields = ", ".join(
        f"t.{name}" if join and name in columns else "NULL"
        for name in ("account", "harness", "cost_usd", "tokens_unknown", "tokens_in", "tokens_cached", "tokens_out")
    )
    placement = "j.placed_account" if "placed_account" in jobs else "NULL"
    clause, bounds = window.sql(epoch.sql("j.created_at"))
    placed = _placed_accounts(db)
    rows = db.execute(f"SELECT j.id, {placement}, {own}, {fields} FROM jobs j {join} WHERE {clause}", bounds)
    totals: dict[str, AccountTotals] = {}
    job_accounts: dict[str, str] = {}
    for job, assigned, is_own, measured, harness, cost, unknown, t_in, cached, t_out in rows:
        fallback = assigned or placed.get(job) or "unknown"
        account = measured or fallback
        if is_own:
            job_accounts[job] = account
        else:
            job_accounts.setdefault(job, fallback)
        old = totals.get(account, AccountTotals(account))
        if unknown:
            t_in = cached = t_out = 0
        else:
            t_in, _, cached, t_out = _normalize_tokens(harness, t_in, cached, t_out)
        usd = resolve_cost(
            harness or "", cost, tokens_unknown=unknown,
            tokens_in=t_in, tokens_cached=cached, tokens_out=t_out,
        ).cost_usd
        totals[account] = AccountTotals(
            account, old.jobs, old.tokens_in + t_in, old.tokens_cached + cached,
            old.tokens_out + t_out, old.shadow_usd + (usd or 0.0),
        )
    for account in job_accounts.values():
        old = totals.get(account, AccountTotals(account))
        totals[account] = replace(old, jobs=old.jobs + 1)
    return tuple(totals[name] for name in sorted(totals))


def _weekly_digest(db: sqlite3.Connection, window: MetricWindow) -> WeeklyDigest:
    epoch.register(db)
    failures = _failure_causes(db, window)
    files, reasons, decisions = Counter(), Counter(), Counter()
    events = _digest_rows(db, "job_events", "detail action", "recorded_at", window)
    for detail, action in events:
        if action == "update-from-main":
            files.update(_listed_files(detail))

    if {"id", "detail", "action", "created_at"} <= _columns(db, "jobs"):
        clause, bounds = window.sql(epoch.sql("created_at"))
        for (detail,) in db.execute(
            f"SELECT job_detail(id, detail) FROM jobs WHERE action = 'update-from-main' AND {clause}", bounds
        ):
            files.update(_job_conflicts(detail))

    answers = _digest_rows(db, "decisions", "question options choice", "answered_at", window)
    for question, raw_options, choice in answers:
        choice = (choice or "").strip()
        if (question or "").lower().startswith("rebase-conflict:"):
            files.update(_listed_files(choice))
            continue
        option = _digest_stop_option(raw_options, choice)
        if option:
            decisions[option] += 1
            if option == "Overrule the finding":
                reason = choice[len(option):].lstrip().removeprefix(":")
                reasons[_digest_label(reason) or _digest_label(question) or "unspecified"] += 1

    qa: dict[str, Counter[str]] = defaultdict(Counter)
    windowed: dict[str, tuple[str, float | None, float | None]] = {}
    runs = _digest_rows(
        db, "qa_runs", "run_id runner scope state result started_at finished_at", "started_at", window
    )
    for run_id, runner, scope, state, result, started, finished in runs:
        if scope in QA_SCOPES and runner:
            windowed[run_id] = (runner, epoch.cell(started), epoch.cell(finished))
            outcomes = qa[runner]
            if state == "cancelled":
                outcomes["cancelled"] += 1
            elif state == "reported" and result in QA_RESULTS:
                outcomes[result] += 1
    _qa_lane_time(db, windowed, qa)

    def top(counts: Counter[str]) -> list[tuple[str, int]]:
        return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:5]

    return WeeklyDigest(
        failure_causes=tuple(CauseCount(*row) for row in top(failures)),
        conflict_files=tuple(ConflictFileCount(*row) for row in top(files)),
        overruled_reasons=tuple(CauseCount(*row) for row in top(reasons)),
        decisions=DecisionBreakdown(
            decisions["Another round"], decisions["Overrule the finding"], decisions["Split"],
        ),
        qa_by_runner=tuple(
            QaRunnerDigest(
                name, counts["PASS"], counts["FAIL"], counts["BLOCKED"], counts["cancelled"],
                int(counts["lanes"]), round(counts["lane_hours"], 3), round(counts["queue_wait_hours"], 3),
                partial=counts["PARTIAL"],
            )
            for name, counts in sorted(qa.items())
        ),
        account_totals=_account_totals(db, window),
        shadow_calibration=_shadow_calibration(db, window),
    )


def _has_critical_high(raw: str | None) -> bool:
    try:
        findings = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return False
    return isinstance(findings, list) and any(
        isinstance(finding, dict) and finding.get("severity") in ("critical", "high") for finding in findings
    )


def _shadow_calibration(db: sqlite3.Connection, window: MetricWindow) -> ShadowCalibrationDigest | None:
    scans = Counter()
    for status, findings in _digest_rows(db, "security_scans", "status findings_json", "updated_at", window):
        scans["total"] += 1
        scans[status] += 1
        scans["critical_high"] += status == "findings" and _has_critical_high(findings)

    classified = Counter()
    newest: dict[tuple[str, str], tuple[tuple[float, float, str], bool, bool]] = {}
    rows = _digest_rows(
        db, "change_classifications",
        "repo ticket_id head status needs_human_risk needs_human_decision created_at updated_at",
        "updated_at", window,
    )
    for repo, ticket_id, head, status, risk, decision, created, updated in rows:
        classified["total"] += 1
        classified[status] += 1
        if status != "ready":
            continue
        key = (str(repo).lower(), str(ticket_id))
        order = (epoch.cell(updated) or 0.0, epoch.cell(created) or 0.0, str(head))
        if key not in newest or order > newest[key][0]:
            newest[key] = (order, bool(risk), bool(decision))
    if not scans["total"] and not classified["total"]:
        return None

    held: set[tuple[str, str]] = set()
    if {"repo", "ticket_id", "reasons"} <= _columns(db, "ship_holds"):
        held = {
            (str(repo).lower(), str(ticket_id))
            for repo, ticket_id, reasons in db.execute("SELECT repo, ticket_id, reasons FROM ship_holds")
            if "paths" in (reasons or "").split(",")
        }
    for key, (_, risk, decision) in newest.items():
        classified["needs_human_risk"] += risk
        classified["needs_human_decision"] += decision
        if risk:
            classified["both_held" if key in held else "classifier_only"] += 1
        elif key in held:
            classified["hold_paths_only"] += 1

    return ShadowCalibrationDigest(
        SecurityScanDigest(*(scans[f.name] for f in fields(SecurityScanDigest))),
        ChangeClassificationDigest(*(classified[f.name] for f in fields(ChangeClassificationDigest))),
    )


def _covered(intervals: list[tuple[float, float]], start: float, end: float) -> float:
    covered, reach = 0.0, start
    for low, high in sorted(intervals):
        low, high = max(low, reach), min(high, end)
        if high > low:
            covered += high - low
            reach = high
    return covered


def _qa_lane_time(
    db: sqlite3.Connection,
    runs: dict[str, tuple[str, float | None, float | None]],
    qa: dict[str, Counter[str]],
) -> None:
    if not runs or not {"run_id", "runner", "agent_id", "started_at", "finished_at"} <= _columns(db, "qa_lanes"):
        return
    lanes: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for run_id, runner, agent_id, started, finished in db.execute(
        "SELECT run_id, runner, agent_id, started_at, finished_at FROM qa_lanes"
    ):
        if run_id not in runs:
            continue
        intervals = lanes[run_id]
        started, finished = epoch.cell(started), epoch.cell(finished)
        launched = agent_id is not None and started is not None
        if not launched:
            continue
        qa[runner]["lanes"] += 1
        if finished is not None:
            qa[runner]["lane_hours"] += (finished - started) / 3600
            intervals.append((started, finished))
    for run_id, intervals in lanes.items():
        runner, started, finished = runs[run_id]
        if started is not None and finished is not None and finished > started:
            idle = finished - started - _covered(intervals, started, finished)
            qa[runner]["queue_wait_hours"] += idle / 3600


def _review_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
) -> list[tuple[str, MetricValue]]:
    rates = _first_verdict_rates(connection, tables)
    if "ticket_state" not in tables:
        missing = _missing("ticket_state")
        return [("prs-reviewed", missing), ("rounds-per-pr", missing), *rates]
    has_approval = "approve_comment_id" in _columns(connection, "ticket_state")
    approval = "approve_comment_id IS NOT NULL OR " if has_approval else ""
    marks = ", ".join("?" for _ in APPROVED_STATES)
    rows = connection.execute(
        f"SELECT review_round, ({approval}workflow_state IN ({marks})) FROM ticket_state",
        APPROVED_STATES,
    ).fetchall()
    reviewed = [(int(rounds or 0), bool(approved)) for rounds, approved in rows]
    reviewed = [(rounds, approved) for rounds, approved in reviewed if rounds or approved]
    count = len(reviewed)
    total = sum(rounds + int(approved) for rounds, approved in reviewed)
    return [
        ("prs-reviewed", count),
        ("rounds-per-pr", _ratio(total, count)),
        *rates,
    ]


def _ratio(part: float, whole: int) -> float | NoRatio:
    return part / whole if whole else NO_RATIO


def _first_verdict_rates(
    connection: sqlite3.Connection,
    tables: set[str],
) -> list[tuple[str, MetricValue]]:
    names = ("first-round-revise-rate", "first-pass-approve-rate")
    for table in ("handled_comments", "review_events", "ship_intents"):
        if table not in tables:
            return [(name, _missing(table)) for name in names]
    approvals = _approvals_sql(tables)
    marks = ", ".join("?" for _ in REVISE_OUTCOMES)
    first: dict[tuple[str, str], str] = {}
    for repo, ticket_id, verdict in connection.execute(
        f"""
        SELECT v.repo, v.ticket_id, v.verdict FROM (
            SELECT repo, ticket_id, comment_id, 'REVISE' AS verdict, 0 AS held
            FROM review_events WHERE outcome IN ({marks})
            UNION ALL SELECT repo, ticket_id, comment_id, 'APPROVE', held FROM ({approvals})
        ) v
        LEFT JOIN handled_comments h
          ON lower(h.repo) = lower(v.repo) AND h.ticket_id = v.ticket_id
         AND h.comment_id = v.comment_id
        WHERE h.rowid IS NOT NULL OR v.held
        ORDER BY h.rowid IS NULL, h.rowid
        """,
        REVISE_OUTCOMES,
    ):
        first.setdefault((str(repo).lower(), str(ticket_id)), str(verdict))
    verdicts = list(first.values())
    return [
        ("first-round-revise-rate", _ratio(verdicts.count("REVISE"), len(verdicts))),
        ("first-pass-approve-rate", _ratio(verdicts.count("APPROVE"), len(verdicts))),
    ]


def _approvals_sql(tables: set[str]) -> str:
    sources = [
        "SELECT repo, ticket_id, comment_id, 0 AS held FROM ship_intents",
        "SELECT repo, ticket_id, comment_id, 1 FROM review_events "
        f"WHERE outcome = '{HELD_APPROVE_OUTCOME}'",
    ]
    if "ship_holds" in tables:
        sources.append("SELECT repo, ticket_id, approve_comment_id, 1 FROM ship_holds")
    if "verdict_acceptances" in tables:
        sources.append("SELECT repo, ticket_id, comment_id, 1 FROM verdict_acceptances")
    return " UNION ALL ".join(sources)


def _handled_count(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
    source: str,
    where: str,
    params: tuple[object, ...],
    needs: tuple[str, ...] = (),
) -> MetricValue:
    clause, bounds = window.sql("t.handled_at")
    return _scalar(
        connection,
        tables,
        (source, "handled_times", *needs),
        f"""
        SELECT COUNT(*) FROM {source} s
        LEFT JOIN handled_times t
          ON lower(t.repo) = lower(s.repo) AND t.ticket_id = s.ticket_id
         AND t.comment_id = s.comment_id
        WHERE {where} AND {clause}
        """,
        (*params, *bounds),
    )


def _stop_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
) -> list[tuple[str, MetricValue]]:
    marks = ", ".join("?" for _ in GO_OUTCOMES)
    gos = (
        _handled_count(
            connection,
            tables,
            window,
            "handled_comments",
            f"""
            (s.outcome IN ({marks}) OR (s.outcome LIKE 'resumed-%' AND EXISTS (
                SELECT 1 FROM jobs j
                WHERE lower(j.repo) = lower(s.repo) AND j.ticket_id = s.ticket_id
                  AND j.source_comment_id = s.comment_id AND json_valid(j.detail)
                  AND json_extract(job_detail(j.id, j.detail), '$.evidence.instructions.cause')
                      IN (?, ?)
            )))
            AND s.comment_id NOT IN
                (SELECT go_comment_id FROM feeder_items WHERE go_comment_id IS NOT NULL)
            """,
            (*GO_OUTCOMES, *GO_CAUSES),
            ("jobs",),
        )
        if "feeder_items" in tables
        else _missing("feeder_items")
    )
    clause, bounds = window.sql("recorded_at")
    return [
        ("hand-written-gos", gos),
        (
            "submitted-invalid",
            _scalar(
                connection,
                tables,
                ("job_events",),
                f"SELECT COUNT(*) FROM job_events WHERE event = 'submitted-invalid' AND {clause}",
                bounds,
            ),
        ),
        *(
            (
                name,
                _handled_count(
                    connection, tables, window, "review_events", "s.outcome = ?", (outcome,)
                ),
            )
            for name, outcome in (
                ("repeat-block-stops", "waiting-max-repeat"),
                ("unsatisfiable-stops", "waiting-max-unsat"),
            )
        ),
    ]


@dataclass(frozen=True)
class _HeadVerdict:
    comment_id: str
    head: str
    round: int
    posted_at: float | None
    changed_lines: int | None


def _loop_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
) -> list[tuple[str, MetricValue]]:
    measures = _verdict_measures(connection, tables, window)
    measures["ci-fix-without-log"] = (
        _ci_fixes_without_log(connection, window) if "jobs" in tables else _missing("jobs")
    )
    return [
        (name, measures[name])
        for name in WINDOWED_METRICS
        if name not in _NON_LOOP_METRICS
    ]


def _verdict_measures(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
) -> dict[str, MetricValue]:
    names = [
        name
        for name in WINDOWED_METRICS
        if name not in _NON_LOOP_METRICS
        and name != "ci-fix-without-log"
    ]
    for table in ("verdict_heads", "review_events", "ship_intents", "jobs", "ticket_transitions"):
        if table not in tables:
            return {name: _missing(table) for name in names}
    if "posted_at" not in _columns(connection, "verdict_heads"):
        return {name: Unrecorded("no-verdict_heads-posted_at-column") for name in names}
    approvals = {
        str(row[0])
        for row in connection.execute(f"SELECT comment_id FROM ({_approvals_sql(tables)})")
    }
    verdicts = _head_verdicts(connection)
    cohort = {key: rows for key, rows in verdicts.items() if window.contains(rows[0].posted_at)}
    risks = _risks(connection, {key: rows[0].comment_id for key, rows in cohort.items()})
    plan_modes = _plan_modes(connection, cohort)
    by_round_2 = sum(
        any(row.comment_id in approvals and row.round <= 2 for row in rows)
        for rows in cohort.values()
    )
    first_approved = {
        key: any(row.comment_id in approvals and row.round <= 1 for row in rows)
        for key, rows in cohort.items()
    }
    high = [key for key in cohort if risks[key] == "high"]
    clause, bounds = window.sql("at")
    merged = {
        (str(repo), str(ticket_id))
        for repo, ticket_id in connection.execute(
            "SELECT DISTINCT lower(repo), ticket_id FROM ticket_transitions "
            f"WHERE to_state = 'merged' AND {clause}",
            bounds,
        )
    }
    measures: dict[str, MetricValue] = {
        "approved-by-round-2-share": _ratio(by_round_2, len(cohort)),
        "verdicts-per-merged-pr": _ratio(
            sum(len(verdicts.get(key, ())) for key in merged), len(merged)
        ),
        "first-round-approve-rate-high-risk": _ratio(
            sum(first_approved[key] for key in high), len(high)
        ),
    }
    for band, low, high_edge in (*LINE_BANDS, ("unknown", None, None)):
        members = [
            key for key, rows in cohort.items() if _in_band(rows[0].changed_lines, low, high_edge)
        ]
        measures[f"first-round-approve-rate-lines-{band}"] = _ratio(
            sum(first_approved[key] for key in members), len(members)
        )
    for mode in PLAN_MODES:
        members = [key for key in cohort if plan_modes[key] == mode]
        measures[f"first-round-approve-rate-plan-{mode}"] = _ratio(
            sum(first_approved[key] for key in members), len(members)
        )
    measures["verdicts-on-accepted-head"] = (
        _verdicts_on_accepted_head(connection, tables, window, verdicts)
        if "handled_times" in tables
        else _missing("handled_times")
    )
    return measures


def _verdicts_on_accepted_head(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
    verdicts: dict[tuple[str, str], list[_HeadVerdict]],
) -> int:
    accepted_sources = "".join(
        f" UNION ALL SELECT {columns} FROM {table}"
        for table, columns in (
            ("ship_holds", "approve_comment_id, held_at"),
            ("verdict_acceptances", "comment_id, accepted_at"),
        )
        if table in tables
    )
    accepted_at: dict[str, float] = {}
    for comment_id, at in connection.execute(
        f"""
        SELECT a.comment_id, MIN(a.at) FROM (
            SELECT comment_id, handled_at AS at FROM handled_times{accepted_sources}
        ) a
        JOIN (
            SELECT comment_id FROM review_events
            UNION SELECT comment_id FROM ({_approvals_sql(tables)})
        ) v ON v.comment_id = a.comment_id
        GROUP BY a.comment_id
        """
    ):
        accepted_at[str(comment_id)] = float(at)
    return sum(
        window.contains(later.posted_at)
        and any(
            earlier.comment_id != later.comment_id
            and earlier.comment_id in accepted_at
            and accepted_at[earlier.comment_id] < later.posted_at
            and matching_head(earlier.head, later.head) is not None
            for earlier in rows
        )
        for rows in verdicts.values()
        for later in rows
        if later.posted_at is not None
    )


def _in_band(lines: int | None, low: int | None, high: int | None) -> bool:
    if low is None:
        return lines is None
    return lines is not None and lines >= low and (high is None or lines < high)


def _head_verdicts(
    connection: sqlite3.Connection,
) -> dict[tuple[str, str], list[_HeadVerdict]]:
    sized = "changed_lines" in _columns(connection, "verdict_heads")
    lines = "changed_lines" if sized else "NULL"
    verdicts: dict[tuple[str, str], list[_HeadVerdict]] = defaultdict(list)
    for repo, ticket_id, comment_id, head, review_round, posted_at, changed in connection.execute(
        f"""
        SELECT lower(repo), ticket_id, comment_id, head, review_round, posted_at, {lines}
        FROM verdict_heads ORDER BY posted_at IS NULL, posted_at, rowid
        """
    ):
        rows = verdicts[(str(repo), str(ticket_id))]
        rows.append(
            _HeadVerdict(
                comment_id=str(comment_id),
                head=str(head or ""),
                round=int(review_round) if review_round is not None else len(rows) + 1,
                posted_at=posted_at,
                changed_lines=changed,
            )
        )
    return verdicts


def _plan_modes(
    connection: sqlite3.Connection,
    cohort: Mapping[tuple[str, str], Sequence[_HeadVerdict]],
) -> dict[tuple[str, str], str]:
    modes = dict.fromkeys(cohort, "none")
    if not cohort:
        return modes
    for repo, ticket_id, created_at, plan_mode in connection.execute(
        """
        SELECT lower(repo), ticket_id, created_at,
               CASE WHEN json_valid(detail) THEN json_extract(detail, '$.plan_mode') END
        FROM jobs
        WHERE action = 'plan' AND state = 'done'
        ORDER BY created_at, rowid
        """
    ):
        key = (str(repo), str(ticket_id))
        if key not in cohort:
            continue
        first_posted_at = cohort[key][0].posted_at
        if created_at is not None and first_posted_at is not None and created_at > first_posted_at:
            continue
        modes[key] = "light" if plan_mode == "light" else "full"
    return modes


def _risks(
    connection: sqlite3.Connection,
    first_comment: dict[tuple[str, str], str],
) -> dict[tuple[str, str], str]:
    by_comment: dict[str, str] = {}
    latest: dict[tuple[str, str], str] = {}
    for repo, ticket_id, comment_id, risk in connection.execute(
        """
        SELECT lower(repo), ticket_id, handoff_comment_id, risk FROM (
            SELECT repo, ticket_id, handoff_comment_id, created_at, rowid AS id,
                   CASE WHEN json_valid(detail) THEN json_extract(detail, '$.risk') END AS risk
            FROM jobs
        ) WHERE risk IS NOT NULL ORDER BY created_at, id
        """
    ):
        latest[(str(repo), str(ticket_id))] = str(risk)
        if comment_id is not None:
            by_comment[str(comment_id)] = str(risk)
    return {
        key: by_comment.get(comment_id) or latest.get(key, "unknown")
        for key, comment_id in first_comment.items()
    }


def _ci_fixes_without_log(connection: sqlite3.Connection, window: MetricWindow) -> int:
    clause, bounds = window.sql("created_at")
    return connection.execute(
        f"""
        SELECT COUNT(*) FROM (
            SELECT head, job_detail(id, detail) AS detail FROM jobs
            WHERE action = 'fix' AND {clause}
        )
        WHERE CASE WHEN json_valid(detail) THEN
              (json_extract(detail, '$.instruction') = 'CI failed on ' || head
               OR json_extract(detail, '$.instruction') LIKE 'failed: %')
              AND COALESCE(json_extract(detail, '$.evidence.ci.log_tail'), '') = ''
          END
        """,
        bounds,
    ).fetchone()[0]


def _followups(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
) -> tuple[FollowUp, ...] | Unrecorded:
    for table in ("followup_filings", "ticket_transitions"):
        if table not in tables:
            return _missing(table)
    clause, bounds = window.sql("t.at")
    return tuple(
        (str(repo), str(ticket_id), f"https://github.com/{repo}/issues/{issue}")
        for repo, ticket_id, issue in connection.execute(
            f"""
            SELECT DISTINCT f.repo, f.ticket_id, f.issue_number FROM followup_filings f
            JOIN ticket_transitions t
              ON lower(t.repo) = lower(f.repo) AND t.ticket_id = f.ticket_id
             AND t.to_state = 'merged'
            WHERE f.status IN ('filed', 'commented', 'auto_closed') AND f.issue_number IS NOT NULL
              AND {clause}
            ORDER BY f.repo, f.ticket_id, f.issue_number
            """,
            bounds,
        )
    )


def _preflight_failures(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow = MetricWindow()
) -> MetricValue:
    if "job_events" not in tables:
        return _missing("job_events")
    clause, bounds = window.sql("recorded_at")
    return sum(
        1
        for (detail,) in connection.execute(
            "SELECT detail FROM job_events WHERE event IN "
            f"('requeued-unstarted', 'requeued-unreachable') AND {clause}",
            bounds,
        )
        if PREFLIGHT_FAILURE.match(str(detail or ""))
    )


def _capped(connection: sqlite3.Connection, tables: set[str]) -> MetricValue:
    parts: list[str] = []
    if "ticket_state" in tables:
        parts.append(
            "SELECT lower(repo), ticket_id FROM ticket_state WHERE workflow_state = 'capped'"
        )
    if "review_events" in tables:
        parts.append(
            "SELECT lower(repo), ticket_id FROM review_events "
            "WHERE outcome IN ('capped-review', 'capped-patch-review')"
        )
    if not parts:
        return _missing("ticket_state")
    return connection.execute(f"SELECT COUNT(*) FROM ({' UNION '.join(parts)})").fetchone()[0]


def _skill_read_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow = MetricWindow(),
) -> list[tuple[str, MetricValue]]:
    names = [f"{metric}-{kind}" for kind in SKILL_KINDS for metric in SKILL_METRICS]
    for table in ("job_telemetry", "jobs"):
        if table not in tables:
            return [(name, _missing(table)) for name in names]
    if "skill_reads" not in _columns(connection, "job_telemetry"):
        return [(name, Unrecorded("no-skill_reads-column")) for name in names]
    recorded: dict[str, list[frozenset[str]]] = {kind: [] for kind in SKILL_KINDS}
    unrecorded = dict.fromkeys(SKILL_KINDS, 0)
    clause, bounds = window.sql("j.created_at")
    for action, detail, raw in connection.execute(
        "SELECT j.action, j.detail, t.skill_reads FROM jobs j "
        "LEFT JOIN job_telemetry t ON t.job_id = j.id "
        "WHERE j.state IN ('done', 'failed') "
        f"AND j.action IN ({', '.join('?' * len(SKILL_KINDS))}) AND {clause}",
        (*SKILL_KINDS, *bounds),
    ):
        if _merge_only(detail):
            continue
        files = _skill_files(raw)
        if files is None:
            unrecorded[action] += 1
        else:
            recorded[action].append(files)
    values: list[tuple[str, MetricValue]] = []
    for kind in SKILL_KINDS:
        jobs = recorded[kind]
        none = Unrecorded("no-skill-reads")
        values += [
            (
                f"router-read-share-{kind}",
                sum(bool(files & ROUTER_SKILLS) for files in jobs) / len(jobs) if jobs else none,
            ),
            (f"skill-files-per-job-{kind}", sum(map(len, jobs)) / len(jobs) if jobs else none),
            (f"skill-reads-unrecorded-{kind}", unrecorded[kind]),
        ]
    return values


def _token_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow = MetricWindow(),
) -> list[tuple[str, MetricValue]]:
    names = [f"{metric}-{kind}" for kind in SKILL_KINDS for metric in TOKEN_METRICS]
    for table in ("job_telemetry", "jobs"):
        if table not in tables:
            return [(name, _missing(table)) for name in names]
    tel_cols = _columns(connection, "job_telemetry")
    if "tokens_unknown" not in tel_cols:
        return [(name, Unrecorded("no-tokens_unknown-column")) for name in names]
    harness_col = "t.harness" if "harness" in tel_cols else "NULL"
    sums = {kind: [0, 0, 0] for kind in SKILL_KINDS}
    measured = dict.fromkeys(SKILL_KINDS, 0)
    unmeasured = dict.fromkeys(SKILL_KINDS, 0)
    clause, bounds = window.sql("j.created_at")
    for action, detail, unknown, harness, raw_in, raw_cached, raw_out in connection.execute(
        "SELECT j.action, j.detail, CASE WHEN t.job_id IS NULL THEN 1 "
        "WHEN t.tokens_unknown IS NULL THEN "
        "COALESCE(t.tokens_in, 0) = 0 AND COALESCE(t.tokens_cached, 0) = 0 AND COALESCE(t.tokens_out, 0) = 0 "
        "ELSE t.tokens_unknown != 0 END, "
        f"{harness_col}, t.tokens_in, t.tokens_cached, t.tokens_out FROM jobs j "
        "LEFT JOIN job_telemetry t ON t.job_id = j.id "
        "WHERE j.state IN ('done', 'failed') "
        f"AND j.action IN ({', '.join('?' * len(SKILL_KINDS))}) AND {clause}",
        (*SKILL_KINDS, *bounds),
    ):
        if _merge_only(detail):
            continue
        if unknown:
            unmeasured[action] += 1
            continue
        measured[action] += 1
        _, uncached, cached, out = _normalize_tokens(harness, raw_in, raw_cached, raw_out)
        sums[action] = [total + count for total, count in zip(sums[action], (uncached, cached, out))]
    values: list[tuple[str, MetricValue]] = []
    for kind in SKILL_KINDS:
        totals = sums[kind] if measured[kind] else [Unrecorded("no-token-readings")] * 3
        values += [(f"{metric}-{kind}", total) for metric, total in zip(TOKEN_SUMS, totals)]
        values.append((f"tokens-unmeasured-{kind}", unmeasured[kind]))
    return values


def _merge_only(detail: object) -> bool:
    try:
        value = json.loads(detail)
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and value.get("kind") == "merge-only"


def _skill_files(raw: object) -> frozenset[str] | None:
    try:
        files = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(files, list) or not all(isinstance(path, str) for path in files):
        return None
    return frozenset(files)


def _tool_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow = MetricWindow(),
) -> list[tuple[str, MetricValue]]:
    names = ("helpers-per-job", "helpers-per-job-max")
    if "job_telemetry" not in tables:
        return [(name, _missing("job_telemetry")) for name in names]
    clause, bounds = window.sql("started_at")
    helpers: list[int] = []
    for (raw,) in connection.execute(
        f"SELECT tool_calls FROM job_telemetry WHERE harness = 'claude' AND {clause}",
        bounds,
    ):
        try:
            counts = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(counts, dict):
            continue
        helpers.append(sum(_count(counts.get(tool)) for tool in HELPER_TOOLS))
    if not helpers:
        return [(name, NO_RATIO) for name in names]
    return [
        ("helpers-per-job", sum(helpers) / len(helpers)),
        ("helpers-per-job-max", max(helpers)),
    ]


def percentile(values: list[float], pct: float) -> float | NoRatio:
    if not values:
        return NO_RATIO
    ordered = sorted(values)
    index = (len(ordered) - 1) * pct
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    weight = index - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def shipped(repo: str, to_state: str) -> bool:
    return to_state in ("merged", "done") or (repo == AUT0_REPO and to_state == "handed-off")


def _first_and_ship_times(
    connection: sqlite3.Connection,
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], float]]:
    first_at: dict[tuple[str, str], float] = {}
    shipped_at: dict[tuple[str, str], float] = {}
    for repo, ticket_id, to_state, at in connection.execute(
        "SELECT lower(repo), ticket_id, to_state, at FROM ticket_transitions ORDER BY at, id"
    ):
        key = (str(repo), str(ticket_id))
        ts = float(at)
        first_at.setdefault(key, ts)
        if shipped(key[0], to_state) and key not in shipped_at:
            shipped_at[key] = ts
    return first_at, shipped_at


def _cycle_times(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow
) -> tuple[MetricValue, MetricValue]:
    if "ticket_transitions" not in tables:
        missing = _missing("ticket_transitions")
        return missing, missing
    first_at, finished_at = _first_and_ship_times(connection)
    hours = [
        max(0.0, (end - first_at[key]) / 3600.0)
        for key, end in finished_at.items()
        if window.contains(end) and key in first_at
    ]
    return percentile(hours, 0.50), percentile(hours, 0.90)


def _wasted_wakes(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow
) -> MetricValue:
    if "jobs" not in tables:
        return _missing("jobs")
    seen: set[tuple[str, str, str]] = set()
    wasted = 0
    for repo, ticket_id, action, source_id, created_at in connection.execute(
        "SELECT lower(repo), ticket_id, action, source_comment_id, created_at "
        "FROM jobs WHERE recipient = 'grok' ORDER BY created_at, rowid"
    ):
        in_window = window.contains(float(created_at))
        if action == "qa-head-moved":
            if in_window:
                wasted += 1
            continue
        source = str(source_id or "")
        if source and source != "-":
            key = (str(repo), str(ticket_id), source)
            if key in seen:
                if in_window:
                    wasted += 1
            else:
                seen.add(key)
    return wasted


def _spend_split(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow
) -> tuple[MetricValue, MetricValue, MetricValue]:
    for table in ("jobs", "job_telemetry"):
        if table not in tables:
            missing = _missing(table)
            return missing, missing, missing
    columns = _columns(connection, "job_telemetry")
    flag = "t.cost_estimated" if "cost_estimated" in columns else "NULL"
    unknown = "t.tokens_unknown" if "tokens_unknown" in columns else "NULL"
    clause, bounds = window.sql("j.created_at")
    productive = 0.0
    wasted = 0.0
    estimated = 0.0
    readings = connection.execute(
        f"SELECT j.state, t.harness, t.cost_usd, {flag}, {unknown}, "
        "t.tokens_in, t.tokens_cached, t.tokens_out "
        f"FROM job_telemetry t JOIN jobs j ON j.id = {owner_job(columns, 't')} "
        f"WHERE {clause}",
        bounds,
    )
    for state, harness, cost_usd, cost_estimated, tokens_unknown, t_in, t_cached, t_out in readings:
        norm_in, _, norm_cached, norm_out = _normalize_tokens(harness, t_in, t_cached, t_out)
        cost = resolve_cost(
            str(harness or ""),
            cost_usd,
            cost_estimated=cost_estimated,
            tokens_unknown=tokens_unknown,
            tokens_in=norm_in,
            tokens_cached=norm_cached,
            tokens_out=norm_out,
        )
        if cost.cost_usd is None:
            continue
        if state in ("failed", "cancelled"):
            wasted += cost.cost_usd
        else:
            productive += cost.cost_usd
        if cost.estimated:
            estimated += cost.cost_usd
    return round(productive, 4), round(wasted, 4), round(estimated, 4)


def _operational_metrics(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow
) -> list[tuple[str, MetricValue]]:
    pe_clause, pe_bounds = window.sql("recorded_at")
    poll_errors = _scalar(
        connection,
        tables,
        ("poll_errors",),
        f"SELECT COUNT(*) FROM poll_errors WHERE {pe_clause}",
        pe_bounds,
    )
    st_clause, st_bounds = window.sql("at")
    stuck_jobs = _scalar(
        connection,
        tables,
        ("ticket_transitions",),
        f"SELECT COUNT(*) FROM ticket_transitions WHERE to_state = 'stuck' AND {st_clause}",
        st_bounds,
    )
    fj_clause, fj_bounds = window.sql("created_at")
    failed_jobs = _scalar(
        connection,
        tables,
        ("jobs",),
        f"SELECT COUNT(*) FROM jobs WHERE state = 'failed' AND {fj_clause}",
        fj_bounds,
    )
    cr_clause, cr_bounds = window.sql("requested_at")
    ci_reruns = _scalar(
        connection,
        tables,
        ("ci_reruns",),
        f"SELECT COUNT(*) FROM ci_reruns WHERE {cr_clause}",
        cr_bounds,
    )
    p50, p90 = _cycle_times(connection, tables, window)
    max_interventions = _handled_count(
        connection,
        tables,
        window,
        "handled_comments",
        "(s.outcome LIKE 'ok-%' OR s.outcome LIKE 'slash-go-%' OR s.outcome LIKE 'resumed-%' "
        "OR s.outcome LIKE 'queued-retry-%' OR s.outcome LIKE 'qa-ruling-%' "
        "OR s.outcome IN ('abandoned', 'handed-off', 'cleared-hold'))",
        (),
    )
    wasted_wakes = _wasted_wakes(connection, tables, window)
    productive_cost, wasted_cost, estimated_cost = _spend_split(connection, tables, window)
    return [
        ("poll-errors", poll_errors),
        ("stuck-jobs", stuck_jobs),
        ("failed-jobs", failed_jobs),
        ("ci-reruns", ci_reruns),
        ("cycle-time-p50-hours", p50),
        ("cycle-time-p90-hours", p90),
        ("max-interventions", max_interventions),
        ("wasted-wakes", wasted_wakes),
        ("productive-cost-usd", productive_cost),
        ("wasted-cost-usd", wasted_cost),
        ("estimated-cost-usd", estimated_cost),
    ]


def _engine_decision_metrics(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow,
) -> list[tuple[str, MetricValue]]:
    if "engine_decisions" not in tables:
        return [(name, _missing("engine_decisions")) for name in _ENGINE_METRICS]
    clause, bounds = window.sql("decided_at")
    grants_total = 0
    escalations_total = 0
    grants_by_rule = dict.fromkeys(GRANT_RULES, 0)
    escalations_by_rule = dict.fromkeys(RULE_NAMES, 0)
    for rule, outcome, count in connection.execute(
        f"SELECT rule, outcome, COUNT(*) FROM engine_decisions WHERE {clause} GROUP BY rule, outcome",
        bounds,
    ):
        total = int(count)
        if outcome == "granted":
            grants_total += total
            if rule in grants_by_rule:
                grants_by_rule[rule] += total
        elif outcome == "escalated":
            escalations_total += total
            if rule in escalations_by_rule:
                escalations_by_rule[rule] += total
    return [
        ("engine-grants-total", grants_total),
        ("engine-escalations-total", escalations_total),
        *((f"engine-grants-{rule}", grants_by_rule[rule]) for rule in GRANT_RULES),
        *((f"engine-escalations-{rule}", escalations_by_rule[rule]) for rule in RULE_NAMES),
    ]


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _normalize_tokens(
    harness: object,
    tokens_in: object,
    tokens_cached: object,
    tokens_out: object,
) -> tuple[int, int, int, int]:
    """Return (total_in, uncached_in, cached, out), normalizing legacy Gemini rows where tokens_in omitted cache reads."""
    t_in = max(0, _count(tokens_in))
    cached = max(0, _count(tokens_cached))
    t_out = max(0, _count(tokens_out))
    if isinstance(harness, str) and harness.strip().lower() == "gemini" and cached > t_in:
        return t_in + cached, t_in, cached, t_out
    return t_in, max(0, t_in - cached), cached, t_out


class _QaRow(NamedTuple):
    repo: str
    ticket_id: str
    head: str
    runner: str
    arm: str
    scope: str
    state: str
    result: str | None
    comment_id: str | None
    started_at: float
    finished_at: float | None
    ruling: str | None
    link: str | None
    job_pr: str | None
    round: int | None
    attempt: int | None
    base: str | None
    scenarios: str | None

    @property
    def reported(self) -> bool:
        return self.state == "reported" and self.result in QA_RESULTS

    def identity(self) -> tuple[object, ...]:
        """Everything two arms must share to judge the same work; None marks a field a legacy row cannot show."""
        try:
            scenarios = json.loads(self.scenarios) if self.scenarios is not None else None
        except json.JSONDecodeError:
            scenarios = None
        if not isinstance(scenarios, list) or not all(isinstance(item, str) for item in scenarios):
            scenarios = None
        return (
            self.repo, self.ticket_id, self.head, self.base,
            None if scenarios is None else tuple(sorted(set(scenarios))),
            self.scope, self.round, self.attempt,
        )

    @property
    def identified(self) -> bool:
        _, _, _, _, scenarios, _, round_, attempt = self.identity()
        return bool(self.runner.strip()) and None not in (scenarios, round_, attempt)


def _qa(connection: sqlite3.Connection, tables: set[str], window: MetricWindow) -> Qa | Unrecorded:
    if "qa_runs" not in tables:
        return _missing("qa_runs")
    ruling = "q.ruling" if "ruling" in _columns(connection, "qa_runs") else "NULL"
    clause, bounds = window.sql("q.started_at")
    link = (
        """(SELECT l.link FROM comment_links l WHERE l.repo = lower(q.repo)
            AND l.ticket_id = q.ticket_id AND l.comment_id = q.comment_id)"""
        if "comment_links" in tables
        else "NULL"
    )

    def job_field(path: str) -> str:
        if "jobs" not in tables:
            return "NULL"
        return f"""(SELECT json_extract(j.detail, '{path}') FROM jobs j
            WHERE j.id = q.job_id AND json_valid(j.detail))"""

    scenarios = (
        """(SELECT json_extract(j.detail, '$.scenarios') FROM jobs j
            WHERE j.id = q.job_id AND json_valid(j.detail)
              AND json_type(j.detail, '$.scenarios') = 'array')"""
        if "jobs" in tables
        else "NULL"
    )
    rows = [
        _QaRow(*row)
        for row in connection.execute(
            f"""
            SELECT lower(q.repo), q.ticket_id, q.head, q.runner, q.arm, q.scope, q.state,
                   q.result, q.comment_id, q.started_at, q.finished_at, {ruling},
                   {link}, {job_field('$.pr_number')}, q.round, q.attempt,
                   {job_field('$.base_commit')}, {scenarios}
            FROM qa_runs q WHERE q.scope IN {QA_SCOPES} AND {clause}
            ORDER BY q.started_at, q.rowid
            """,
            bounds,
        )
    ]
    approved = _approved_heads(connection, tables)
    by_runner: dict[str, list[_QaRow]] = defaultdict(list)
    for row in rows:
        by_runner[row.runner].append(row)
    agreed, disagreed, excluded = _qa_pairs(rows, _qa_pr_numbers(connection, tables))
    return Qa(
        runners=tuple(_qa_runner(name, by_runner[name], approved) for name in sorted(by_runner)),
        agreed=agreed,
        disagreed=disagreed,
        excluded=tuple(excluded[reason] for reason in QA_PAIR_EXCLUSIONS),
    )


def _qa_runner(
    name: str,
    rows: list[_QaRow],
    approved: dict[tuple[str, str], list[str]] | Unrecorded,
) -> QaRunner:
    reported = [row for row in rows if row.reported]
    ruled = [row for row in reported if row.ruling in ("right", "wrong")]
    return QaRunner(
        name=name,
        runs=tuple(sum(row.scope == scope for row in rows) for scope in QA_SCOPES),
        results=tuple(sum(row.result == result for row in reported) for result in QA_RESULTS),
        median_minutes=_median(
            [
                (row.finished_at - row.started_at) / 60
                for row in reported
                if row.finished_at is not None
            ]
        ),
        fail_on_approved=_fails_on_approved(reported, approved),
        wrong_fail=_wrong(ruled, "FAIL"),
        wrong_pass=_wrong(ruled, "PASS"),
    )


def _fails_on_approved(
    reported: list[_QaRow], approved: dict[tuple[str, str], list[str]] | Unrecorded
) -> MetricValue:
    if isinstance(approved, Unrecorded):
        return approved
    return sum(
        row.result == "FAIL"
        and any(
            matching_head(head, row.head) is not None
            for head in approved.get((row.repo, row.ticket_id), ())
        )
        for row in reported
    )


def _wrong(ruled: list[_QaRow], result: str) -> int | None:
    if not ruled:
        return None
    return sum(row.result == result and row.ruling == "wrong" for row in ruled)


def _median(values: list[float]) -> float | NoRatio:
    if not values:
        return NO_RATIO
    values = sorted(values)
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2


def _approved_heads(
    connection: sqlite3.Connection, tables: set[str]
) -> dict[tuple[str, str], list[str]] | Unrecorded:
    for table in ("verdict_heads", "ship_intents", "review_events"):
        if table not in tables:
            return _missing(table)
    approve = (
        "v.verdict = 'APPROVE' OR (v.verdict IS NULL AND a.comment_id IS NOT NULL)"
        if "verdict" in _columns(connection, "verdict_heads")
        else "a.comment_id IS NOT NULL"
    )
    heads: dict[tuple[str, str], list[str]] = defaultdict(list)
    for repo, ticket_id, head in connection.execute(
        f"""
        SELECT DISTINCT lower(v.repo), v.ticket_id, v.head FROM verdict_heads v
        LEFT JOIN ({_approvals_sql(tables)}) a ON a.comment_id = v.comment_id
        WHERE {approve}
        """
    ):
        heads[(str(repo), str(ticket_id))].append(str(head))
    return heads


def _qa_pairs(
    rows: list[_QaRow], pr_numbers: dict[tuple[str, str], str]
) -> tuple[int, tuple[QaDisagreement, ...], Counter[str]]:
    excluded: Counter[str] = Counter()
    groups: dict[tuple[object, ...], dict[str, list[_QaRow]]] = defaultdict(lambda: defaultdict(list))
    arms_on_head: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    unidentified: list[_QaRow] = []
    for row in rows:
        if not row.reported:
            continue
        if not row.identified:
            unidentified.append(row)
            continue
        groups[row.identity()][row.arm].append(row)
        arms_on_head[(row.repo, row.ticket_id, row.head)].add(row.arm)
    ambiguous: set[tuple[object, ...]] = set()
    for row in unidentified:
        partial = row.identity()
        duplicates = {
            identity
            for identity, arms in groups.items()
            if row.arm in arms and all(a is None or a == b for a, b in zip(partial, identity))
        }
        ambiguous |= duplicates
        excluded["ambiguous-arms" if duplicates else "insufficient-identity"] += 1
    agreed = 0
    disagreed: list[QaDisagreement] = []
    for identity, arms in groups.items():
        primaries, shootouts = arms.get("primary", []), arms.get("shootout", [])
        members = len(primaries) + len(shootouts)
        if identity in ambiguous:
            excluded["ambiguous-arms"] += members
            continue
        if not primaries or not shootouts:
            row = (primaries or shootouts)[0]
            other = "shootout" if primaries else "primary"
            seen = other in arms_on_head[(row.repo, row.ticket_id, row.head)]
            excluded["mismatched-identity" if seen else "missing-counterpart"] += members
            continue
        if len(primaries) > 1 or len(shootouts) > 1:
            excluded["ambiguous-arms"] += members
            continue
        primary, shootout = primaries[0], shootouts[0]
        if primary.runner.strip().lower() == shootout.runner.strip().lower():
            excluded["same-runner"] += 2
            continue
        if primary.result not in ("PASS", "FAIL") or shootout.result not in ("PASS", "FAIL"):
            excluded["incomplete-result"] += 2
            continue
        if primary.result == shootout.result:
            agreed += 1
            continue
        pr = pr_numbers.get((primary.repo, primary.ticket_id), primary.ticket_id)
        disagreed.append(
            QaDisagreement(
                primary.repo,
                primary.ticket_id,
                primary.head,
                *(
                    QaReported(row.runner, str(row.result), _qa_link(row, pr))
                    for row in (primary, shootout)
                ),
            )
        )
    disagreed.sort(key=lambda row: (*_run_key(row.repo, row.ticket_id), row.head))
    return agreed, tuple(disagreed), excluded


def _qa_pr_numbers(connection: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], str]:
    if "ticket_sources" not in tables:
        return {}
    return {
        (str(repo), str(ticket_id)): str(pr)
        for repo, ticket_id, pr in connection.execute(
            "SELECT lower(repo), ticket_id, pr_number FROM ticket_sources WHERE pr_number IS NOT NULL"
        )
    }


def _qa_link(row: _QaRow, pr: str) -> str:
    if row.comment_id is None:
        return "no-comment"
    if row.link:
        return row.link
    return f"https://github.com/{row.repo}/pull/{row.job_pr or pr}#issuecomment-{row.comment_id}"


SCORECARD_VERSION = 1
_USAGE_FIELDS = ("tokens_measured", "cost_usd_measured", "tokens_estimated", "cost_usd_estimated")
_VOLUME_FIELDS = ("escalations", *_USAGE_FIELDS)


def _release_line(row: dict) -> str:
    parts = [row["project"], row["period"], "outcomes", str(row["outcomes"])]
    for name, cell in row.items():
        if not isinstance(cell, dict):
            continue
        value = _none_text(cell["value"])
        if "p50" in cell:
            value = f"p50 {_none_text(cell['p50'])} p90 {_none_text(cell['p90'])}"
        parts.append(f"{name} {value} {cell['label']} {cell['covered']}/{cell['total']}")
    return " ".join(parts)


def _release_values(row: dict) -> dict[str, float | None]:
    delivered = row["escape_rate"]["total"] if row else 0
    values = {}
    for name, cell in row.items():
        if isinstance(cell, dict):
            values[name] = cell["value"]
            if name in _VOLUME_FIELDS:
                complete = delivered and cell["covered"] == cell["total"] and cell["value"] is not None
                values[name] = round(cell["value"] / delivered, 6) if complete else None
            if "p90" in cell:
                values[f"{name}_p90"] = cell["p90"]
    return values


def _release_assessment(delta: dict[str, float | None]) -> str:
    if (delta["escape_rate"] or 0) > 0 or (delta["verified_delivery"] or 0) < 0:
        return "regressed"
    if delta["escape_rate"] is None:
        return "insufficient"
    gains = {
        name: value if name in ("verified_delivery", "first_review_approve") else -value
        for name, value in delta.items() if value
    }
    if not gains:
        return "unchanged"
    if gains.keys() - {"first_review_approve"} and all(gain > 0 for gain in gains.values()):
        return "improved"
    return "mixed"


def _release_sample(row: dict) -> dict[str, int]:
    if not row:
        return {"outcomes": 0, "settled": 0}
    return {"outcomes": row["outcomes"], "settled": row["escape_rate"]["covered"]}


def release_comparison(row: dict, base: dict) -> dict:
    values, previous = _release_values(row), _release_values(base)
    delta = {}
    for name in values or previous:
        value, old = values.get(name), previous.get(name)
        delta[name] = None if value is None or old is None else round(value - old, 6)
    return {
        "sample": {"current": _release_sample(row), "baseline": _release_sample(base)},
        "delta": delta,
        "assessment": "unchanged" if row == base else _release_assessment(delta),
    }


def _scorecard_comparison(current: Metrics, baseline: Metrics) -> list[dict]:
    def totals(metrics: Metrics) -> dict[str, dict]:
        return {r["project"]: r for r in metrics.release_scorecard.get("rows", []) if r["period"] == "all"}

    now, before = totals(current), totals(baseline)
    return [
        {"project": project, **release_comparison(now.get(project, {}), before.get(project, {}))}
        for project in sorted(now.keys() | before.keys())
    ]


def _release_usage(
    db: sqlite3.Connection, cutoff: MetricWindow
) -> dict[post_ship.Key, list[dict[str, float]]]:
    jobs = _columns(db, "jobs")
    if not {"id", "repo", "ticket_id"} <= jobs:
        return {}
    detail = "CASE WHEN detail LIKE '%prompt_cost%' THEN job_detail(id, detail) END" if "detail" in jobs else "NULL"
    clause, bounds = cutoff.sql("epoch(created_at)") if "created_at" in jobs else ("1", ())
    by_ticket: dict[post_ship.Key, list[dict[str, float]]] = defaultdict(list)
    by_job: dict[str, dict[str, float]] = {}
    for job, repo, ticket, raw in db.execute(
        f"SELECT id, lower(repo), ticket_id, {detail} FROM jobs WHERE {clause}", bounds
    ):
        usage: dict[str, float] = {}
        prompt = _parse_detail(raw).get("prompt_cost")
        if isinstance(prompt, dict) and prompt.get("job_id", job) == job:
            estimate = prompt.get("estimated_tokens")
            if type(estimate) is int and estimate >= 0:
                usage["tokens_estimated"] = estimate
        by_job[job] = usage
        by_ticket[repo, str(ticket)].append(usage)

    columns = _columns(db, "job_telemetry")
    if "job_id" not in columns:
        return by_ticket
    fields = ", ".join(
        name if name in columns else "NULL"
        for name in (
            "harness", "cost_usd", "cost_estimated", "tokens_unknown", "tokens_in", "tokens_cached", "tokens_out"
        )
    )
    for job, harness, cost, estimated, unknown, raw_in, cached, raw_out in db.execute(
        f"SELECT {owner_job(columns, 't')}, {fields} FROM job_telemetry t"
    ):
        if job not in by_job:
            continue
        t_in, _, cached, t_out = _normalize_tokens(harness, raw_in, cached, raw_out)
        counts = dict(tokens_in=t_in, tokens_cached=cached, tokens_out=t_out)
        if not tokens_known(unknown, **counts):
            continue
        usage = by_job[job]
        usage["tokens_measured"] = usage.get("tokens_measured", 0) + t_in + t_out
        usd = resolve_cost(harness or "", cost, cost_estimated=estimated, tokens_unknown=unknown, **counts)
        if usd.cost_usd is not None:
            name = "cost_usd_estimated" if usd.estimated else "cost_usd_measured"
            usage[name] = usage.get(name, 0) + usd.cost_usd
    return by_ticket


def _score_cell(value: float | None, covered: int, total: int, label: str = "measured") -> dict:
    return {
        "value": value if covered else None,
        "label": label if covered else "unavailable",
        "covered": covered,
        "total": total,
    }


def _score_rate(values: list[bool], total: int) -> dict:
    return _score_cell(round(sum(values) / len(values), 4) if values else None, len(values), total)


def _score_distribution(values: list[float], total: int) -> dict:
    p50 = _metric_json_value(percentile(values, 0.5))
    p90 = _metric_json_value(percentile(values, 0.9))
    return {**_score_cell(p50, len(values), total), "p50": p50, "p90": p90}


def _release_scorecard(db: sqlite3.Connection, window: MetricWindow, outcomes: list[dict]) -> dict:
    if not outcomes:
        return {"version": SCORECARD_VERSION, "rows": []}
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for outcome in outcomes:
        project, at = outcome["project"], outcome["at"]
        period = datetime.fromtimestamp(at, timezone.utc).strftime("%G-W%V") if at is not None else "unknown"
        for key in ((project, period), (project, "all"), ("all", "all")):
            groups[key].append(outcome)

    cutoff = MetricWindow(until=window.until)
    usage = _release_usage(db, cutoff)
    decisions = _columns(db, "engine_decisions")
    recorded = {"repo", "ticket_id", "outcome"} <= decisions
    escalations: Counter[post_ship.Key] = Counter()
    if recorded:
        clause, bounds = cutoff.sql("decided_at")
        escalations.update(
            (repo, str(ticket)) for repo, ticket in db.execute(
                f"SELECT lower(repo), ticket_id FROM engine_decisions WHERE outcome = 'escalated' AND {clause}", bounds
            )
        )

    rows = []
    for (project, period), members in sorted(groups.items()):
        tickets = [(m["project"], ticket) for m in members for ticket in m["tickets"]]
        jobs = [job for key in tickets for job in usage.get(key, ())]
        delivered = [m for m in members if m["status"] == "delivered"]
        deliveries = [m["status"] == "delivered" for m in members if m["status"] != "incomplete"]
        approvals = [m["first_decision"] == "approve" for m in delivered if m["first_decision"] != "unknown"]
        rounds = [m["rounds"]["value"] for m in delivered if m["rounds"]["label"] == "measured"]
        escapes = [m["escaped"] for m in delivered if m["escaped"] is not None]
        hours = [m["cycle_hours"] for m in delivered if m["cycle_hours"] is not None]
        row = {
            "project": project,
            "period": period,
            "outcomes": len(members),
            "verified_delivery": _score_rate(deliveries, len(members)),
            "first_review_approve": _score_rate(approvals, len(delivered)),
            "rounds": _score_distribution(rounds, len(delivered)),
            "escape_rate": _score_rate(escapes, len(delivered)),
            "escalations": _score_cell(
                sum(escalations[k] for k in tickets), len(members) if recorded else 0, len(members)
            ),
            "cycle_hours": _score_distribution(hours, len(delivered)),
        }
        for name in _USAGE_FIELDS:
            values = [job[name] for job in jobs if name in job]
            label = "estimated" if name.endswith("_estimated") else "measured"
            row[name] = _score_cell(round(sum(values), 6), len(values), len(jobs), label)
        rows.append(row)
    return {"version": SCORECARD_VERSION, "rows": rows}


_SCORECARD_ROLES = {"plan": "plan", "build": "build", "fix": "build", "review": "review"}
_SCORECARD_ROLE_ORDER = {"plan": 0, "build": 1, "review": 2}
_SCORECARD_REVISE_OUTCOMES = (*REVISE_OUTCOMES, "waiting-max-repeat", "waiting-max-unsat")
_SCORECARD_REJECTED_PREFIXES = (
    "rejected", "stale", "duplicate", "superseded", "refused", "ignored", "after-", "ticket-",
)
_SCORECARD_REJECTED_OUTCOMES = frozenset({"abandoned", "blocked-review"})


class _ScorecardJob(NamedTuple):
    ticket: tuple[str, str]
    state: str
    elapsed: float | None
    shadow_usd: float | None
    known_total: int | None
    exit_code: int | None


class _ScorecardVerdict(NamedTuple):
    round: int
    approved: bool
    posted: float | None = None
    sequence: int = 0


def _known_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and text.lower() != "unknown" else None


def _parse_detail(raw: object) -> dict[str, object]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _routed_harness(routing: Mapping[str, object], action: str, plan_mode: object = None) -> str | None:
    if action == "review":
        return _known_text(routing.get("reviewer"))
    if action == "plan":
        if isinstance(routing.get("planner"), str):
            return _known_text(routing.get("planner"))
        if plan_mode == "light":
            return None
    return _known_text(routing.get("builder"))


def _finite_elapsed(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if 0.0 <= seconds < float("inf"):
            return seconds
    return None


def _is_rejected_handled_outcome(outcome: str) -> bool:
    return outcome in _SCORECARD_REJECTED_OUTCOMES or outcome.startswith(_SCORECARD_REJECTED_PREFIXES)


def _approval_comment_ids(connection: sqlite3.Connection, tables: set[str]) -> set[tuple[str, str, str]]:
    approvals: set[tuple[str, str, str]] = set()
    sources = (
        (
            "ship_intents",
            {"repo", "ticket_id", "comment_id"},
            "SELECT lower(repo), ticket_id, comment_id FROM ship_intents WHERE comment_id IS NOT NULL",
            (),
        ),
        (
            "review_events",
            {"repo", "ticket_id", "comment_id", "outcome"},
            "SELECT lower(repo), ticket_id, comment_id FROM review_events "
            "WHERE outcome = ? AND comment_id IS NOT NULL",
            (HELD_APPROVE_OUTCOME,),
        ),
        (
            "ship_holds",
            {"repo", "ticket_id", "approve_comment_id"},
            "SELECT lower(repo), ticket_id, approve_comment_id FROM ship_holds "
            "WHERE approve_comment_id IS NOT NULL",
            (),
        ),
        (
            "verdict_acceptances",
            {"repo", "ticket_id", "comment_id"},
            "SELECT lower(repo), ticket_id, comment_id FROM verdict_acceptances WHERE comment_id IS NOT NULL",
            (),
        ),
    )
    for table, required, sql, params in sources:
        if table in tables and required <= _columns(connection, table):
            approvals.update(
                (str(repo).lower(), str(ticket_id), str(comment_id))
                for repo, ticket_id, comment_id in connection.execute(sql, params)
            )
    return approvals


def _scorecard_verdicts(connection: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], list[_ScorecardVerdict]]:
    epoch.register(connection)
    if "verdict_heads" not in tables:
        return {}
    cols = _columns(connection, "verdict_heads")
    if not {"repo", "ticket_id", "comment_id"} <= cols:
        return {}
    approvals = _approval_comment_ids(connection, tables)
    has_review_events = (
        "review_events" in tables
        and {"repo", "ticket_id", "comment_id", "outcome"} <= _columns(connection, "review_events")
    )
    accepted_revises: set[tuple[str, str, str]] = set()
    rejected_handled: set[tuple[str, str, str]] = set()
    if has_review_events:
        marks = ", ".join("?" for _ in _SCORECARD_REVISE_OUTCOMES)
        accepted_revises = {
            (str(repo).lower(), str(ticket_id), str(comment_id))
            for repo, ticket_id, comment_id in connection.execute(
                f"SELECT lower(repo), ticket_id, comment_id FROM review_events "
                f"WHERE outcome IN ({marks}) AND comment_id IS NOT NULL",
                _SCORECARD_REVISE_OUTCOMES,
            )
        }
    elif "handled_comments" in tables and {"repo", "ticket_id", "comment_id", "outcome"} <= _columns(
        connection, "handled_comments"
    ):
        rejected_handled = {
            (str(repo).lower(), str(ticket_id), str(comment_id))
            for repo, ticket_id, comment_id, outcome in connection.execute(
                "SELECT lower(repo), ticket_id, comment_id, outcome FROM handled_comments "
                "WHERE comment_id IS NOT NULL AND outcome IS NOT NULL"
            )
            if _is_rejected_handled_outcome(str(outcome).strip().lower())
        }
    round_col = "review_round" if "review_round" in cols else "NULL"
    verdict_col = "verdict" if "verdict" in cols else "NULL"
    posted_col = epoch.sql("posted_at") if "posted_at" in cols else "NULL"
    order = f"posted_at IS NULL, {posted_col}, rowid" if "posted_at" in cols else "rowid"
    verdicts: dict[tuple[str, str], list[_ScorecardVerdict]] = defaultdict(list)
    for sequence, (repo, ticket_id, comment_id, review_round, verdict, posted) in enumerate(
        connection.execute(
            f"SELECT lower(repo), ticket_id, comment_id, {round_col}, {verdict_col}, {posted_col} "
            f"FROM verdict_heads ORDER BY {order}"
        )
    ):
        repo_key = str(repo).lower()
        ticket_key = str(ticket_id)
        comment_key = (repo_key, ticket_key, str(comment_id))
        verdict_text = verdict.strip().upper() if isinstance(verdict, str) else ""
        if comment_key in approvals:
            approved = True
        elif has_review_events:
            if comment_key not in accepted_revises:
                continue
            approved = False
        else:
            if verdict_text in ("APPROVE", "BLOCKED") or comment_key in rejected_handled:
                continue
            approved = False
        rows = verdicts[(repo_key, ticket_key)]
        round_no = (
            review_round
            if isinstance(review_round, int) and not isinstance(review_round, bool) and review_round > 0
            else len(rows) + 1
        )
        rows.append(_ScorecardVerdict(round_no, approved, posted, sequence))
    return verdicts


def _settled_escapes(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow
) -> dict[tuple[str, str], bool]:
    if "ticket_transitions" not in tables:
        return {}
    _, ship_times = _first_and_ship_times(connection)
    schema = {
        table: {column.lower() for column in _columns(connection, table)}
        for table in ("feeder_items", "feeder_main_fix", "ticket_state", "shipped_outcomes")
        if table in tables
    }
    settled_window = MetricWindow(
        window.since, datetime.now(timezone.utc).timestamp() if window.until is None else window.until
    )
    return {
        outcome.key: outcome.regressed
        for outcome in post_ship.outcomes(connection, schema, ship_times)
        if settled_window.contains(outcome.settled_at)
    }


def _model_scorecard(
    connection: sqlite3.Connection, tables: set[str], window: MetricWindow
) -> tuple[ModelScorecardRow, ...]:
    epoch.register(connection)
    job_cols = _columns(connection, "jobs") if "jobs" in tables else set()
    if not {"id", "repo", "ticket_id", "action", "state", "created_at"} <= job_cols:
        return ()

    detail_col = "job_detail(j.id, j.detail)" if "detail" in job_cols else "NULL"
    recipient_col = "j.recipient" if "recipient" in job_cols else "NULL"

    exp_cols = _columns(connection, "job_exposure") if "job_exposure" in tables else set()
    exp_join = "LEFT JOIN job_exposure e ON e.job_id = j.id" if "job_id" in exp_cols else ""
    exp_present = "e.job_id IS NOT NULL" if exp_join else "0"
    has_exp_model_col = bool(exp_join and "model" in exp_cols)
    has_exp_effort_col = bool(exp_join and "effort" in exp_cols)
    exp_fields = ", ".join(f"e.{c}" if exp_join and c in exp_cols else "NULL" for c in ("harness", "model", "effort"))

    tel_cols = _columns(connection, "job_telemetry") if "job_telemetry" in tables else set()
    tel_join = "LEFT JOIN job_telemetry t ON t.job_id = j.id" if "job_id" in tel_cols else ""
    tel_present = "t.job_id IS NOT NULL" if tel_join else "0"
    tel_fields = ", ".join(
        f"t.{c}" if tel_join and c in tel_cols else "NULL"
        for c in ("harness", "elapsed_seconds", "cost_usd", "cost_estimated",
                  "tokens_unknown", "tokens_in", "tokens_cached", "tokens_out", "exit_code")
    )

    actions = tuple(_SCORECARD_ROLES)
    marks = ", ".join("?" for _ in actions)
    query = (
        f"SELECT {epoch.sql('j.created_at')}, lower(j.repo), j.ticket_id, j.action, j.state, {recipient_col}, "
        f"{detail_col}, {exp_present}, {exp_fields}, {tel_present}, {tel_fields} FROM jobs j {exp_join} {tel_join} "
        f"WHERE j.state IN ('done', 'failed') AND j.action IN ({marks})"
    )

    groups: dict[tuple[str, str, str, str], list[_ScorecardJob]] = defaultdict(list)
    bucket_tickets: dict[tuple[str, str, str, str], set[tuple[str, str]]] = defaultdict(set)
    for (
        created_at, repo, ticket_id, action, state, recipient, raw_detail,
        has_exposure, exp_harness, exp_model, exp_effort,
        has_telemetry, tel_harness, elapsed_seconds, cost_usd, cost_estimated,
        tokens_unknown, t_in, cached, t_out, exit_code,
    ) in connection.execute(query, actions):
        detail = _parse_detail(raw_detail)
        if detail.get("kind") == "merge-only":
            continue
        action_str = str(action)
        routing = detail.get("routing")
        routing_dict = routing if isinstance(routing, dict) else None
        plan_mode = detail.get("plan_mode")
        harness = (
            _known_text(exp_harness)
            or _known_text(tel_harness)
            or _known_text(recipient)
            or (_routed_harness(routing_dict, action_str, plan_mode) if routing_dict else None)
            or "unknown"
        )
        raw_model, raw_effort = (
            routed_slot(routing_dict, action=action_str, harness=harness, plan_mode=plan_mode)
            if routing_dict and harness != "unknown"
            else (None, None)
        )
        model_arg = raw_model if isinstance(raw_model, str) else None
        effort_arg = raw_effort if isinstance(raw_effort, str) else None
        if (model_arg is not None and MODEL_TOKEN.fullmatch(model_arg) is None) or (
            effort_arg is not None and effort_arg not in EFFORTS
        ):
            routed_model = routed_effort = None
        else:
            routed_model = _known_text(model_arg)
            routed_effort = _known_text(effort_arg)

        observed_model = _known_text(exp_model)
        observed_effort = _known_text(exp_effort)
        exposure_recorded_model = bool(has_exposure and has_exp_model_col)
        exposure_recorded_effort = bool(has_exposure and has_exp_effort_col)
        model = (observed_model if exposure_recorded_model else routed_model) or "unknown"
        if exposure_recorded_effort:
            effort = observed_effort or "unknown"
        elif (
            routed_effort is not None
            and routed_effort_applies(harness, routed_model)
            and (
                not exposure_recorded_model
                or (
                    observed_model is not None
                    and (routed_model is None or observed_model.lower() == routed_model.lower())
                )
            )
        ):
            effort = routed_effort
        else:
            effort = "unknown"

        bucket = (_SCORECARD_ROLES[action_str], harness, model, effort)
        ticket = (str(repo).lower(), str(ticket_id))
        bucket_tickets[bucket].add(ticket)
        if not window.contains(created_at):
            continue

        shadow_usd: float | None = None
        eff_harness = _known_text(tel_harness) or harness
        norm_in, _, norm_cached, norm_out = _normalize_tokens(eff_harness, t_in, cached, t_out)
        if has_telemetry:
            c_in, c_cached, c_out = (0, 0, 0) if tokens_unknown else (norm_in, norm_cached, norm_out)
            shadow_usd = resolve_cost(
                eff_harness, cost_usd, cost_estimated=cost_estimated,
                tokens_unknown=tokens_unknown, tokens_in=c_in, tokens_cached=c_cached, tokens_out=c_out,
            ).cost_usd

        known_total = (
            norm_in + norm_out
            if type(tokens_unknown) is int and tokens_unknown == 0
            else None
        )
        groups[bucket].append(
            _ScorecardJob(
                ticket, str(state), _finite_elapsed(elapsed_seconds), shadow_usd,
                known_total, exit_code if type(exit_code) is int else None,
            )
        )

    settled = _settled_escapes(connection, tables, window) if bucket_tickets else {}
    escapes = {
        bucket: [settled[ticket] for ticket in tickets if ticket in settled]
        for bucket, tickets in bucket_tickets.items()
    }
    verdicts = _scorecard_verdicts(connection, tables)
    rows: list[ModelScorecardRow] = []
    for bucket in sorted(groups.keys() | {bucket for bucket, evaluable in escapes.items() if evaluable}):
        role, harness, model, effort = bucket
        evaluable = escapes.get(bucket, [])
        escape_pct = round(100.0 * sum(evaluable) / len(evaluable), 4) if evaluable else None
        members = groups.get(bucket, [])
        if not members:
            rows.append(
                ModelScorecardRow(
                    role, harness, model, effort, 0, 0, None, None, None, None, None, None, None, escape_pct,
                )
            )
            continue
        tickets = {job.ticket for job in members}
        reviewed = [ticket for ticket in tickets if verdicts.get(ticket)]
        r1_approve_pct = (
            round(100.0 * sum(any(v.approved and v.round <= 1 for v in verdicts[t]) for t in reviewed) / len(reviewed), 4)
            if reviewed else None
        )
        avg_review_rounds = (
            round(sum(max(v.round for v in verdicts[t]) for t in reviewed) / len(reviewed), 4)
            if reviewed else None
        )
        fail_pct = round(100.0 * sum(job.state == "failed" for job in members) / len(members), 4)
        known = [job.known_total for job in members if job.known_total is not None]
        avg_total_tokens = round(sum(known) / len(known), 4) if known else None
        exit0_fail_pct = round(
            100.0 * sum(job.state == "failed" and job.exit_code == 0 for job in members) / len(members), 4,
        )
        med = _median([job.elapsed for job in members if job.elapsed is not None])
        median_elapsed = None if isinstance(med, NoRatio) else round(med, 4)
        priced_usd = [job.shadow_usd for job in members if job.shadow_usd is not None]
        priced_tickets = {job.ticket for job in members if job.shadow_usd is not None}
        shadow_usd_per_ticket = round(sum(priced_usd) / len(priced_tickets), 4) if priced_tickets else None
        rows.append(
            ModelScorecardRow(
                role, harness, model, effort, len(members), len(tickets),
                r1_approve_pct, avg_review_rounds, fail_pct, median_elapsed, shadow_usd_per_ticket,
                avg_total_tokens, exit0_fail_pct, escape_pct,
            )
        )
    rows.sort(key=lambda row: (_SCORECARD_ROLE_ORDER.get(row.role, 99), row.harness, row.model, row.effort))
    return tuple(rows)


@dataclass(frozen=True)
class SkillCohortRow:
    """Outcome summary stratified by action, skills_lock_sha, and router-skill read compliance."""

    action: str
    skills_lock_sha: str
    compliance: str  # "router-read" | "skipped" | "unrecorded"
    jobs: int
    tickets: int
    r1_approve_pct: float | None
    avg_review_rounds: float | None
    fail_pct: float
    shadow_usd_per_ticket: float | None
    avg_total_tokens: float | None


def skill_cohorts(
    connection: sqlite3.Connection,
    tables: set[str],
    window: MetricWindow = MetricWindow(),
) -> tuple[SkillCohortRow, ...]:
    """Stratify job outcomes by (action, skills_lock_sha, skill_reads compliance)."""
    epoch.register(connection)
    job_cols = _columns(connection, "jobs") if "jobs" in tables else set()
    if not {"id", "repo", "ticket_id", "action", "state", "created_at"} <= job_cols:
        return ()

    detail_col = "j.detail" if "detail" in job_cols else "NULL"
    recipient_col = "j.recipient" if "recipient" in job_cols else "NULL"

    exp_cols = _columns(connection, "job_exposure") if "job_exposure" in tables else set()
    exp_join = "LEFT JOIN job_exposure e ON e.job_id = j.id" if "job_id" in exp_cols else ""
    lock_col = "e.skills_lock_sha" if exp_join and "skills_lock_sha" in exp_cols else "NULL"
    exp_harness_col = "e.harness" if exp_join and "harness" in exp_cols else "NULL"

    tel_cols = _columns(connection, "job_telemetry") if "job_telemetry" in tables else set()
    tel_join = "LEFT JOIN job_telemetry t ON t.job_id = j.id" if "job_id" in tel_cols else ""
    tel_present = "t.job_id IS NOT NULL" if tel_join else "0"
    skill_reads_col = "t.skill_reads" if tel_join and "skill_reads" in tel_cols else "NULL"
    tel_fields = ", ".join(
        f"t.{c}" if tel_join and c in tel_cols else "NULL"
        for c in ("harness", "elapsed_seconds", "cost_usd", "cost_estimated",
                  "tokens_unknown", "tokens_in", "tokens_cached", "tokens_out", "exit_code")
    )

    clause, bounds = window.sql(epoch.sql("j.created_at"))
    marks = ", ".join("?" for _ in SKILL_KINDS)
    query = (
        f"SELECT lower(j.repo), j.ticket_id, j.action, j.state, {recipient_col}, {detail_col}, "
        f"{lock_col}, {exp_harness_col}, {tel_present}, {skill_reads_col}, {tel_fields} "
        f"FROM jobs j {exp_join} {tel_join} "
        f"WHERE j.state IN ('done', 'failed') AND j.action IN ({marks}) AND {clause}"
    )

    groups: dict[tuple[str, str, str], list[_ScorecardJob]] = defaultdict(list)
    for (
        repo, ticket_id, action, state, recipient, raw_detail,
        raw_lock, exp_harness, has_telemetry, raw_skill_reads,
        tel_harness, elapsed_seconds, cost_usd, cost_estimated,
        tokens_unknown, t_in, cached, t_out, exit_code,
    ) in connection.execute(query, (*SKILL_KINDS, *bounds)):
        if _merge_only(raw_detail):
            continue
        lock = _known_text(raw_lock) or "unknown"
        files = _skill_files(raw_skill_reads)
        if files is None:
            compliance = "unrecorded"
        elif files & ROUTER_SKILLS:
            compliance = "router-read"
        else:
            compliance = "skipped"
        eff_harness = _known_text(tel_harness) or _known_text(exp_harness) or _known_text(recipient) or "unknown"
        norm_in, _, norm_cached, norm_out = _normalize_tokens(eff_harness, t_in, cached, t_out)
        shadow_usd: float | None = None
        if has_telemetry:
            c_in, c_cached, c_out = (0, 0, 0) if tokens_unknown else (norm_in, norm_cached, norm_out)
            shadow_usd = resolve_cost(
                eff_harness, cost_usd, cost_estimated=cost_estimated,
                tokens_unknown=tokens_unknown, tokens_in=c_in, tokens_cached=c_cached, tokens_out=c_out,
            ).cost_usd
        known_total = (
            norm_in + norm_out
            if type(tokens_unknown) is int and tokens_unknown == 0
            else None
        )
        groups[(str(action), lock, compliance)].append(
            _ScorecardJob(
                (str(repo).lower(), str(ticket_id)), str(state), _finite_elapsed(elapsed_seconds), shadow_usd,
                known_total, exit_code if type(exit_code) is int else None,
            )
        )

    if not groups:
        return ()
    verdicts = _scorecard_verdicts(connection, tables)
    compliance_order = {"router-read": 0, "skipped": 1, "unrecorded": 2}
    rows: list[SkillCohortRow] = []
    for (action, lock, compliance), members in groups.items():
        tickets = {job.ticket for job in members}
        reviewed = [ticket for ticket in tickets if verdicts.get(ticket)]
        r1_approve_pct = (
            round(100.0 * sum(any(v.approved and v.round <= 1 for v in verdicts[t]) for t in reviewed) / len(reviewed), 4)
            if reviewed else None
        )
        avg_review_rounds = (
            round(sum(max(v.round for v in verdicts[t]) for t in reviewed) / len(reviewed), 4)
            if reviewed else None
        )
        fail_pct = round(100.0 * sum(job.state == "failed" for job in members) / len(members), 4)
        known = [job.known_total for job in members if job.known_total is not None]
        avg_total_tokens = round(sum(known) / len(known), 4) if known else None
        priced_usd = [job.shadow_usd for job in members if job.shadow_usd is not None]
        priced_tickets = {job.ticket for job in members if job.shadow_usd is not None}
        shadow_usd_per_ticket = round(sum(priced_usd) / len(priced_tickets), 4) if priced_tickets else None
        rows.append(
            SkillCohortRow(
                action, lock, compliance, len(members), len(tickets),
                r1_approve_pct, avg_review_rounds, fail_pct, shadow_usd_per_ticket, avg_total_tokens,
            )
        )
    rows.sort(key=lambda row: (row.action, row.skills_lock_sha, compliance_order.get(row.compliance, 9)))
    return tuple(rows)
