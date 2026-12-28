"""QA runs (#763): decide each head's QA scope, queue the qa jobs, keep qa_runs.

QaCoordinator, held as Dispatcher.qa, is the only writer of qa_runs and reaches
the dispatcher only through QaPort. decide_scope is pure: the caller gathers the
facts.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol, Union, get_args, runtime_checkable

from lib import job_detail, qa_audit
from lib.approver_commands import SlashQa, SlashQaWaive
from lib.dispatch.constants import ORCHESTRATOR, PAUSE_CLEARS, REJECTED_QA_NO_SCENARIOS, TERMINAL_STATES
from lib.dispatch.helpers import (
    _accepted_approve,
    _comment_link,
    _comment_order,
    _evidence_job_owns_handoff,
    _is_evidence_check_approve,
    _round_number,
    _scope,
    action_pull_number,
)
from lib.dispatch.transitions import write_workflow_state
from lib.design_contract import Gap, Resolution, bind
from lib.dispatch.types import Comment, QaDiff, QaTargets, RouteError, TrackedTicket
from lib.factory_md import QA_RUNNERS, QaConfig, QaMix
from lib.feeder_gates import path_matches
from lib.handoff import HandoffError, matching_head, parse_comment
from lib.job_state import has_job_events
from lib.journeys import ID as JOURNEY_ID, FeatureJourney, FeatureMap, Journey, QaPlan
from lib.markdown_items import MARKDOWN
from lib.qa_lane_profiles import REASON_CODES, LaneSelection, ReasonCode, policy_identity, select_qa_lane
from lib.qa_lane_progress import Attempt, LaunchFailureClass, Milestone, ProgressRecorder
from lib.qa_evidence import MANIFEST_NAME, has_visual_evidence
from lib.qa_mixed_policy import (
    ProjectMixOptIn,
    ProviderReadiness,
    ReaderSupport,
    SavedQaMix,
    WorkerSupport,
    resolve_activation,
)
from lib.qa_runner_policy import MIXED_LANE_RUNNERS, MIXED_POLICY_SCHEME, decide_qa_runner, parse_assignment_record
from lib.qa_storage import PASS_OUTPUT, pack_key
from lib.queue import (
    JOB_ATTEMPTS,
    QA_RECIPIENT,
    QA_RECOVERY_ATTEMPT,
    Job,
    JobRequest,
    SQLiteJobQueue,
    cancel_queued,
)
from lib.redact import redact
from lib.update_check import HeadDiff

if TYPE_CHECKING:
    from markdown_it.token import Token

    from lib.evidence.scenarios import LiveScenarios
    from lib.hold import HoldDecision
    from lib.qa_attribution import Cause, LaneChecks, Role
    from lib.role_context import KnowledgeContext

OPEN_STATES = ("queued", "running")
RECOVERY_MARKER = "**Re-run QA on current primary**"
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_CLOUD_PAIR = frozenset({"claude-cloud", "cursor-cloud"})
_GEMINI_LANE = MIXED_LANE_RUNNERS["gemini-cloud"]
_QA_RUN = re.compile(r"^\s*<!--\s*qa-run\s+([A-Za-z0-9._:-]+)\s*-->\s*$", re.MULTILINE)
_QA_RUN_MENTION = re.compile(r"<!--\s*qa-run\b")
_QA_RUN_LINE = re.compile(r"[ \t]*<!--[ \t]*qa-run[ \t]+([A-Za-z0-9._:-]+)[ \t]*-->[ \t]*")
_REFUSED_LAUNCH = "launch-failed:LaunchFailed"
_TAGGED = re.compile(r"^\s*(?:[-*+]\s+)?(\[(blocking|drift)\].*?)\s*$")
_EVIDENCE = re.compile(r"^\s*(?:[-*+]\s+)?Evidence:\s*(\S+)", re.MULTILINE)
_TARGET = re.compile(r"\btarget ([A-Za-z0-9][\w-]*)/([A-Za-z0-9][\w-]*)")
_QA_SCENARIO_ID = re.compile(r"^qa-[1-9][0-9]*$")
_NON_FAILURE_RESULT_WORDS = frozenset({"Verified", "Passed", "Needs human"})
_RESULT_WORDS = ("Verified", "Passed", "Needs human", "Failed", "Drift")
_PIPE_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_HEADERLESS_QA_ROW = re.compile(r"^\s*qa-[0-9]+\s*\|", re.IGNORECASE)
_TAGGED_CLAIM = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?[*_]*\[(blocking|drift|unresolved)\][*_]*(.*)$",
    re.IGNORECASE,
)
_HTML_BREAK = re.compile(r"^<br\s*/?>$", re.IGNORECASE)
_CLAIM_QA_REF = re.compile(r"(?<![A-Za-z0-9_-])(qa-[0-9]+)(?![A-Za-z0-9_-])", re.IGNORECASE)
_LEADING_CLAIM_QA = re.compile(r"^\s*(?:[(\[]+\s*)*(qa-[0-9]+)(?![A-Za-z0-9_-])", re.IGNORECASE)
_LEADING_LEGACY_FINDING = re.compile(r"^\s*(?:[(\[]+\s*)*f-1(?![A-Za-z0-9_-])", re.IGNORECASE)
_EXTRA_LEGACY_REF = re.compile(
    r"(?<![A-Za-z0-9_-])(?:f-[0-9]+|s-[0-9]+|scenario\s+[0-9]+)(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_HTTPS_URL = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+$")
_QA_RESULTS = ("PASS", "PARTIAL", "FAIL", "BLOCKED")
NOT_QA_REASON = "not tagged qa: (verified outside live QA)"
_NOT_LIVE_MAX_ENTRIES = 20
_NOT_LIVE_MAX_CRITERION = 32
_NOT_LIVE_MAX_REASON = 200


def _recovery_run_ids(body: str) -> list[str]:
    """The run IDs of a recovery command whose marker and qa-run lines each
    stand alone as a top-level block, outside code; empty unless there is
    exactly one of each."""
    lines = body.splitlines()
    markers = 0
    run_ids: list[str] = []
    for token in MARKDOWN.parse(body):
        if token.level != 0 or token.map is None or token.map[1] - token.map[0] != 1:
            continue
        line = lines[token.map[0]]
        if token.type == "paragraph_open" and line.strip() == RECOVERY_MARKER:
            markers += 1
        elif token.type == "html_block" and (match := _QA_RUN_LINE.fullmatch(line)):
            run_ids.append(match.group(1))
    return run_ids if markers == 1 else []


@dataclass(frozen=True)
class HoldView:
    approver: str
    author_allowed: bool
    decision: HoldDecision


@dataclass(frozen=True)
class Prior:
    run_id: str
    head: str
    result: str


@dataclass(frozen=True)
class ScopeInput:
    live_ids: tuple[str, ...] | None
    baseline: Prior | None
    same_patch_pass: Prior | None
    touched: bool
    lines: int | None
    full_rerun_lines: int
    unpassed: tuple[str, ...]


CoveredNoRunReason = Literal["qa-not-required", "qa-no-scenarios"]
COVERED_NO_RUN_REASONS: Final[frozenset[str]] = frozenset(get_args(CoveredNoRunReason))
QaTrigger = Literal["review", "approve"]


@dataclass(frozen=True)
class Run:
    scope: str
    scenario_ids: tuple[str, ...]


@dataclass(frozen=True)
class NoRun:
    reason: str
    result: str | None = None

    def __post_init__(self) -> None:
        if self.result is None and self.reason not in COVERED_NO_RUN_REASONS:
            raise ValueError(f"unsupported no-run reason without result: {self.reason!r}")


@dataclass(frozen=True)
class _LaneFrom:
    detail: Mapping[str, object]
    same_head: bool


@dataclass(frozen=True)
class _RerunPlan:
    run: Run
    runner: str
    patch_id: str | None
    review_round: int
    attempt: int
    live: LiveScenarios | None
    assignment: Mapping[str, object] | None = None
    base_commit: str | None = None
    targets: Mapping[str, dict] | None = None
    visual_gaps: tuple[dict, ...] = ()
    lane_from: _LaneFrom | None = None

    def __post_init__(self) -> None:
        if not self.run.scenario_ids:
            raise ValueError("rerun plan requires at least one scenario id")


def decide_scope(facts: ScopeInput) -> Run | NoRun:
    """The first match wins (docs/SPEC.md section 4.2.1)."""
    if facts.same_patch_pass is not None:
        return NoRun(f"carried:{facts.same_patch_pass.run_id}", facts.same_patch_pass.result)
    if facts.baseline is not None and not facts.touched:
        return NoRun(f"carried:{facts.baseline.run_id}", facts.baseline.result)
    if not facts.live_ids:
        return NoRun("qa-no-scenarios") if facts.touched else NoRun("qa-not-required")
    if facts.baseline is None or facts.lines is None or facts.lines > facts.full_rerun_lines:
        return Run("full", facts.live_ids)
    return Run("targeted", facts.unpassed or facts.live_ids)


@dataclass(frozen=True)
class Covered:
    report_id: str | None = None


@dataclass(frozen=True)
class Failed:
    report_id: str


@dataclass(frozen=True)
class Drifted:
    report_id: str


@dataclass(frozen=True)
class EnvFailed:
    failures: int


@dataclass(frozen=True)
class Running:
    pass


@dataclass(frozen=True)
class Missing:
    pass


QaStatus = Covered | Failed | Drifted | EnvFailed | Running | Missing


@dataclass(frozen=True)
class Proceed:
    pass


@dataclass(frozen=True)
class Wait:
    outcome: str


@dataclass(frozen=True)
class HonorOverrule:
    report_id: str


@dataclass(frozen=True)
class FixFromQa:
    report_id: str


@dataclass(frozen=True)
class ReviewFix:
    report_id: str | None
    drift_report_id: str | None = None


@dataclass(frozen=True)
class EnsureQa:
    pass


@dataclass(frozen=True)
class RetryQa:
    pass


@dataclass(frozen=True)
class ParkQa:
    pass


@dataclass(frozen=True)
class MaintainSkill:
    report_id: str


@dataclass(frozen=True)
class CancelQa:
    pass


@dataclass(frozen=True)
class CheckEvidence:
    report_id: str


GateAction = (
    Proceed
    | HonorOverrule
    | Wait
    | FixFromQa
    | ReviewFix
    | EnsureQa
    | RetryQa
    | ParkQa
    | MaintainSkill
    | CancelQa
    | CheckEvidence
)

ENV_RETRIES = 1
QaDiagnosisCause = Union["Cause", Literal["drift"]]


@dataclass(frozen=True)
class QaDiagnosisSource:
    run_id: str | None
    attempt: int | None
    runner: str | None
    arm: str | None
    comment_id: str | None
    link: str | None
    evidence_link: str | None
    lane: int | None = None


@dataclass(frozen=True)
class QaDiagnosisAttribution:
    cause: QaDiagnosisCause
    role: Role
    inconclusive: bool


@dataclass(frozen=True)
class QaDiagnosis:
    head: str
    criterion: str | None
    scenario: str | None
    observed_result: str
    attribution: QaDiagnosisAttribution
    source: QaDiagnosisSource
    next_check: str


@dataclass(frozen=True)
class QaFix:
    link: str
    evidence_link: str | None
    failed: tuple[str, ...]
    diagnosis: QaDiagnosis | None = None


@dataclass(frozen=True)
class QaEvidence:
    report_id: str
    result: str | None
    report_url: str | None
    evidence_url: str | None


def report_revision(comment: Comment) -> str:
    payload = json.dumps(
        {
            "id": comment.id,
            "edited_at": None if comment.edited_at is None else float(comment.edited_at),
            "body": comment.body,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def failed_column(qa: QaFix | None) -> str | None:
    return json.dumps(sorted(qa.failed)) if qa is not None and qa.failed else None


def report_id_column(qa: QaFix | None) -> str | None:
    if qa is None or qa.diagnosis is None or not qa.diagnosis.source.comment_id:
        return None
    return qa.diagnosis.source.comment_id


def report_revision_for(ticket: TrackedTicket, report_id: str | None) -> str | None:
    if not report_id:
        return None
    report = next((comment for comment in ticket.comments if comment.id == report_id), None)
    return None if report is None else report_revision(report)


def unique_primary_qa_run(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    head: str | None,
    report_id: str | None,
) -> str | None:
    if not head or not report_id:
        return None
    rows = connection.execute(
        """
        SELECT run_id, head, state, result
        FROM qa_runs
        WHERE repo = ? AND ticket_id = ? AND arm = 'primary' AND comment_id = ?
        ORDER BY rowid
        """,
        (*key, report_id),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if row["state"] != "reported" or row["result"] != "FAIL":
        return None
    run_id = str(row["run_id"])
    if row["head"] == head:
        return run_id
    carried_rows = connection.execute(
        """
        SELECT run_id, reason
        FROM qa_runs
        WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
          AND state = 'reported' AND result = 'FAIL' AND scope = 'none'
          AND reason LIKE 'carried:%'
        ORDER BY rowid DESC
        """,
        (*key, head),
    ).fetchall()
    for carried_row in carried_rows:
        carried = str(carried_row["reason"]).removeprefix("carried:")
        seen = {str(carried_row["run_id"])}
        while carried and carried not in seen:
            seen.add(carried)
            if carried == run_id:
                return run_id
            source = connection.execute(
                "SELECT reason FROM qa_runs WHERE run_id = ?",
                (carried,),
            ).fetchone()
            if source is None:
                break
            reason = source["reason"] or ""
            carried = reason.removeprefix("carried:") if reason.startswith("carried:") else ""
    return None


def _carried_report(connection: sqlite3.Connection, job: sqlite3.Row) -> str | None:
    detail = json.loads(job_detail.load_row(connection, job["id"], job["detail"]) or "{}")
    evidence = detail.get("evidence")
    qa = evidence.get("qa") if isinstance(evidence, dict) else None
    report_id = qa.get("report_id") if isinstance(qa, dict) else None
    return report_id if isinstance(report_id, str) else None


def _approving_carried(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    approve_id: str,
    report_id: str,
) -> bool:
    approving = connection.execute(
        """
        SELECT id, detail FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
          AND handoff_comment_id = ?
        ORDER BY rowid LIMIT 1
        """,
        (ticket.repo.lower(), ticket.ticket_id, approve_id),
    ).fetchone()
    return approving is not None and _carried_report(connection, approving) == report_id


def _overrule_honored(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    head: str,
    report_id: str,
) -> bool:
    key = (ticket.repo.lower(), ticket.ticket_id)
    run_id = unique_primary_qa_run(connection, key, head, report_id)
    if run_id is None:
        return False
    report = next((comment for comment in ticket.comments if comment.id == report_id), None)
    if report is None:
        return False
    tokens = MARKDOWN.parse(report.body)
    rows = _validated_scenario_rows(tokens)
    if rows is None:
        return False
    failed = {qa_id for qa_id, word in rows if word == "Failed"}
    if not failed or not _finding_claims_match(tokens, failed):
        return False
    revision = report_revision(report)
    matched = connection.execute(
        """
        SELECT o.scenario_id, stop.qa_failed
        FROM qa_overrules AS o
        JOIN review_events AS stop
          ON stop.repo = o.repo
         AND stop.ticket_id = o.ticket_id
         AND stop.comment_id = o.verdict_id
         AND stop.outcome IN ('waiting-max-repeat', 'capped-review')
         AND stop.qa_report_id = o.report_id
         AND stop.qa_head = o.head
         AND stop.qa_run_id = o.qa_run_id
         AND stop.qa_report_revision = o.report_revision
        JOIN review_events AS overrule
          ON overrule.repo = o.repo
         AND overrule.ticket_id = o.ticket_id
         AND overrule.comment_id = o.comment_id
         AND overrule.outcome = 'overruled-finding'
        WHERE o.repo = ?
          AND o.ticket_id = ?
          AND o.head = ?
          AND o.qa_run_id = ?
          AND o.report_id = ?
          AND o.report_revision = ?
        """,
        (*key, head, run_id, report_id, revision),
    ).fetchall()
    overruled: set[str] = set()
    for row in matched:
        if not row["qa_failed"]:
            continue
        try:
            stop_failed = json.loads(row["qa_failed"])
        except (TypeError, ValueError):
            continue
        if isinstance(stop_failed, list) and row["scenario_id"] in stop_failed:
            overruled.add(str(row["scenario_id"]))
    return failed <= overruled


def decide_gate(
    verdict: str,
    status: QaStatus,
    *,
    waited_out: bool = False,
    checked: bool = False,
    overruled: bool = False,
) -> GateAction:
    match verdict, status:
        case "APPROVE", Covered(report_id) if report_id and not checked:
            return CheckEvidence(report_id)
        case "APPROVE", Covered():
            return Proceed()
        case "APPROVE", Failed(report_id) if overruled:
            return HonorOverrule(report_id)
        case "APPROVE", Failed(report_id):
            return FixFromQa(report_id)
        case "APPROVE", Drifted(report_id):
            return MaintainSkill(report_id)
        case "APPROVE", EnvFailed(failures) if failures <= ENV_RETRIES:
            return RetryQa()
        case "APPROVE", EnvFailed():
            return ParkQa()
        case "APPROVE", Running():
            return Wait("approve-qa-running")
        case "APPROVE", Missing():
            return EnsureQa()
        case "REVISE", Failed(report_id):
            return ReviewFix(report_id, report_id)
        case "REVISE", Drifted(report_id):
            return ReviewFix(None, report_id)
        case "REVISE", Running() if not waited_out:
            return Wait("revise-qa-running")
        case "REVISE", _:
            return ReviewFix(None)
        case "BLOCKED", Running():
            return CancelQa()
        case "BLOCKED", _:
            return Proceed()
    raise ValueError(f"no QA gate row for {verdict!r}")


def _arms(qa: QaConfig, primary: str | None = None) -> tuple[tuple[str, str], ...]:
    lead = primary or qa.runners[0].name
    arms = [(lead, "primary")]
    if qa.shootout:
        arms.extend((runner.name, "shootout") for runner in qa.runners if runner.name != lead)
    return tuple(arms)


def _under_paths(qa: QaConfig, diff: HeadDiff | None) -> tuple[bool, int | None]:
    if diff is None:
        return True, None
    changed = [lines for path, lines in diff.files if not qa.paths or path_matches(qa.paths, path)]
    return bool(changed), sum(changed)


def _design_refs(ticket: TrackedTicket) -> tuple[str, ...]:
    from lib.brief.qa import design_ref_ok
    from lib.feeder.template import parse_brief_design_refs

    if ticket.brief_comment is None:
        return ()
    return tuple(ref for ref in parse_brief_design_refs(ticket.brief_comment.body) if design_ref_ok(ref))


def _manifests(ticket: TrackedTicket) -> tuple[str, ...]:
    return tuple(ref for ref in _design_refs(ticket) if "://" not in ref and ref.endswith(".json"))


def _wanted_targets(live: LiveScenarios | None, scenario_ids: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    wanted = {}
    for scenario in live.scenarios if live else ():
        if scenario.id in scenario_ids and (found := _TARGET.search(scenario.steps) or _TARGET.search(scenario.passes)):
            wanted[scenario.id] = (found[1], found[2])
    return wanted


def _bound_targets(
    resolutions: Sequence[Resolution], wanted: Mapping[str, tuple[str, str]]
) -> tuple[dict[str, dict], tuple[dict, ...]]:
    targets = {qa_id: bind(resolutions, board, state) for qa_id, (board, state) in wanted.items()}
    gaps: list[dict] = []
    for gap in [g for r in resolutions for g in r.record()["gaps"]] + [
        g for target in targets.values() for g in target.get("unavailable", ())
    ]:
        if gap not in gaps:
            gaps.append(gap)
    return targets, tuple(gaps)


def _preserved_visuals(detail: Mapping[str, object]) -> tuple[dict[str, dict], tuple[dict, ...]]:
    targets = {item["id"]: item["target"] for item in detail.get("live") or () if "target" in item}
    return targets, tuple(detail.get("visual_gaps") or ())


def _not_live_payload(live: LiveScenarios | None) -> list[dict[str, str]]:
    if live is None:
        return []
    return [
        {
            "criterion": item.criterion[:_NOT_LIVE_MAX_CRITERION],
            "reason": item.reason[:_NOT_LIVE_MAX_REASON],
        }
        for item in live.not_live[:_NOT_LIVE_MAX_ENTRIES]
    ]


def _journeys_from_detail(raw: object) -> tuple[Journey, ...]:
    """Journeys from a queued scenario, or () when malformed."""
    if not isinstance(raw, list) or not raw:
        return ()
    journeys = []
    for item in raw:
        if not (
            isinstance(item, Mapping)
            and item.keys() == {"id", "new"}
            and isinstance(item["id"], str)
            and JOURNEY_ID.fullmatch(item["id"])
            and type(item["new"]) is bool
        ):
            return ()
        journeys.append(Journey(item["id"], new=item["new"]))
    return tuple(journeys) if len({j.id for j in journeys}) == len(journeys) else ()


def _live_from_detail(detail: Mapping[str, object]) -> LiveScenarios:
    from lib.evidence.scenarios import LiveScenarios, NotLive, Scenario

    return LiveScenarios(
        scenarios=tuple(
            Scenario(
                item["id"],
                item["criterion"],
                item["steps"],
                item["passes"],
                item["pack"],
                tuple(item["saves"]),
                _journeys_from_detail(item.get("journeys")),
            )
            for item in detail.get("live") or ()
        ),
        regression=tuple(detail.get("regression") or ()),
        new=tuple(detail.get("new") or ()),
        not_live=tuple(
            NotLive(item["criterion"], item["reason"])
            for item in detail.get("not_live") or ()
        ),
    )


def _base_commit(diff: HeadDiff | None, ticket: TrackedTicket, head: str) -> str | None:
    if diff is not None and diff.base_commit is not None and diff.base_commit != head:
        return diff.base_commit
    if ticket.pr_base_sha is not None and ticket.pr_base_sha != head:
        return ticket.pr_base_sha
    return None


def _preserved_base_commit(
    detail: Mapping[str, object], ticket: TrackedTicket, head: str
) -> str | None:
    recorded = detail.get("base_commit")
    if isinstance(recorded, str) and recorded and recorded != head:
        return recorded
    return _base_commit(None, ticket, head)


def _configured_runner(candidates: Sequence[str], qa: QaConfig) -> str:
    configured = tuple(item.name for item in qa.runners)
    configured_set = set(configured)
    for name in candidates:
        if name in configured_set:
            return name
    return configured[0]


def _mixed_runner(assignment: object) -> str | None:
    if not isinstance(assignment, dict) or assignment.get("scheme") != MIXED_POLICY_SCHEME:
        return None
    try:
        return parse_assignment_record(assignment).selected.runner
    except ValueError:
        return None


def _carried(
    detail: Mapping[str, object], runner: str, qa: QaConfig
) -> tuple[str, Mapping[str, object] | None]:
    assignment = detail.get("assignment") if isinstance(detail, Mapping) else None
    if not isinstance(assignment, dict):
        return _configured_runner((runner,), qa), None
    if (mixed := _mixed_runner(assignment)) is not None:
        return mixed, assignment
    selected = assignment.get("selected")
    if not isinstance(selected, dict):
        return _configured_runner((runner,), qa), None
    chosen = selected.get("runner")
    if not isinstance(chosen, str) or chosen not in QA_RUNNERS:
        return _configured_runner((runner,), qa), None
    fallbacks = assignment.get("fallbacks")
    fallback_names = [
        item["runner"]
        for item in (fallbacks if isinstance(fallbacks, list) else ())
        if isinstance(item, dict) and isinstance(item.get("runner"), str)
    ]
    return _configured_runner((chosen, *fallback_names, runner), qa), assignment


def _prior_detail(connection: sqlite3.Connection, row: sqlite3.Row, key: str) -> dict[str, object] | None:
    inline = job_detail.as_object(row["detail"])
    if inline is None:
        return None
    spilled = inline.get(job_detail.MARKER, [])
    if not isinstance(spilled, list) or not all(isinstance(name, str) for name in spilled):
        return None
    if key not in spilled:
        return inline
    if key in inline:
        return None
    try:
        detail = job_detail.as_object(job_detail.load_row(connection, row["job_id"], row["detail"]))
    except (OSError, ValueError):
        return None
    return detail if detail is not None and key in detail else None


def _first_dispatch(connection: sqlite3.Connection, ticket: TrackedTicket) -> dict[str, object] | None:
    row = connection.execute(
        """
        SELECT jobs.id AS job_id, jobs.detail FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
        WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.arm = 'primary'
        ORDER BY qa_runs.rowid LIMIT 1
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    if row is None:
        return None
    return _prior_detail(connection, row, "assignment") or {}


@dataclass(frozen=True)
class _FreshDispatch:
    exploration: dict[str, object] | None
    lane_policy: dict[str, str | bool] | None


def _has_lane_policy(qa: QaConfig) -> bool:
    return not (type(qa.lane_profiles) is tuple and not qa.lane_profiles)


_LANE_POLICY_KEYS = frozenset({"schema", "reason", "default", "policy", "lane"})
_LANE_POLICY_DIGEST = re.compile(r"qa-lane-policy:v1:[0-9a-f]{16}")
_LANE_DIGEST = re.compile(r"qa-lane:v1:[0-9a-f]{16}")


def _lane_inputs(
    ticket: TrackedTicket,
    run: Run,
    live: LiveScenarios | None,
) -> tuple[QaPlan | None, list[str], bool]:
    from lib.evidence.criteria import issue_criteria
    from lib.evidence.scenarios import from_plan

    brief = ticket.brief_comment
    plan = QaPlan.parse(brief.body) if brief is not None else None
    trusted = not ticket.issue_refresh_failed and (brief is None or brief.edited_at is None)
    live_by_id = {scenario.id: scenario for scenario in live.scenarios} if live else {}
    if plan is not None:
        criteria = issue_criteria(ticket.issue_body)
        planned = {scenario.id: scenario for scenario in from_plan(plan).scenarios}
        trusted = (
            trusted
            and live is not None
            and (criteria is None or plan.edited((item.id, item.text) for item in criteria) is None)
            and all(
                sid in planned and live_by_id.get(sid) in (planned[sid], replace(planned[sid], journeys=()))
                for sid in run.scenario_ids
            )
        )
    checks = [live_by_id[sid].criterion for sid in run.scenario_ids if sid in live_by_id]
    return plan, checks, trusted


def _select_lane(
    ticket: TrackedTicket,
    qa: QaConfig,
    run: Run,
    live: LiveScenarios | None,
    *,
    feature_map: FeatureMap | None,
    exploratory: bool,
) -> dict[str, str | bool] | None:
    if not _has_lane_policy(qa):
        return None
    plan, checks, trusted = _lane_inputs(ticket, run, live)
    return select_qa_lane(
        qa, plan=plan, feature_map=feature_map, selected_checks=checks, trusted=trusted, exploratory=exploratory,
    ).audit_record()


def lane_policy_event(connection: sqlite3.Connection, job_id: str) -> dict | None:
    if not has_job_events(connection):
        return None
    row = connection.execute(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-lane-policy' ORDER BY id LIMIT 1", (job_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        event = json.loads(row["detail"])
    except (TypeError, ValueError):
        return {}
    return event if isinstance(event, dict) else {}


def _recorded_lane(detail: Mapping[str, object]) -> dict[str, str | bool] | None:
    record = detail.get("lane_policy")
    if (
        not isinstance(record, dict)
        or record.keys() != _LANE_POLICY_KEYS
        or type(record["schema"]) is not str
        or record["schema"] != "qa-lane-audit/v1"
        or type(record["reason"]) is not str
        or record["reason"] not in REASON_CODES
        or type(record["default"]) is not bool
        or (record["reason"] == "variant_selected") is record["default"]
        or type(record["policy"]) is not str
        or not _LANE_POLICY_DIGEST.fullmatch(record["policy"])
        or type(record["lane"]) is not str
        or not _LANE_DIGEST.fullmatch(record["lane"])
    ):
        return None
    return dict(record)


def _default_lane_record(qa: QaConfig, reason: ReasonCode, identity: str) -> dict[str, str | bool]:
    return LaneSelection(qa.lane, None, True, reason, identity).audit_record()


_PriorLane = dict[str, str | bool] | Literal["unbound"] | None


def _lane_covers(qa: QaConfig, prior: _PriorLane, current: dict[str, str | bool]) -> bool:
    if prior is None:
        return False
    if prior == "unbound":
        return current["default"] is True
    if prior["policy"] != current["policy"]:
        return False
    if prior["default"]:
        return prior["lane"] == _default_lane_record(qa, "no_variants", str(current["policy"]))["lane"]
    return not current["default"] and prior["lane"] == current["lane"]


def _carried_lane(
    ticket: TrackedTicket,
    qa: QaConfig,
    run: Run,
    live: LiveScenarios | None,
    prior: Mapping[str, object],
    *,
    same_head: bool,
    exploratory: bool,
) -> dict[str, str | bool] | None:
    if not _has_lane_policy(qa):
        return None
    recorded = _recorded_lane(prior)
    if recorded is None:
        return None
    identity = policy_identity(qa)
    if recorded["policy"] != identity:
        return _default_lane_record(qa, "invalid_policy", identity)
    if recorded["default"]:
        default_lane = _default_lane_record(qa, "no_variants", identity)["lane"]
        return recorded if recorded["lane"] == default_lane else None
    if not same_head:
        return _default_lane_record(qa, "missing_binding", identity)
    plan, checks, trusted = _lane_inputs(ticket, run, live)
    feature_map = (
        FeatureMap(qa.verify, "", tuple(FeatureJourney(j.id, "") for j in plan.journeys if not j.new))
        if plan is not None and isinstance(qa.verify, str)
        else None
    )
    selection = select_qa_lane(
        qa, plan=plan, feature_map=feature_map, selected_checks=checks, trusted=trusted, exploratory=exploratory,
    )
    if not selection.is_default and selection.audit_record()["lane"] == recorded["lane"]:
        return recorded
    return _default_lane_record(qa, "untrusted_binding", identity)


def _exploration_request(
    ticket: TrackedTicket,
    qa: QaConfig,
    run: Run,
    live: LiveScenarios | None,
    arm: str,
) -> dict[str, object] | None:
    policy = qa.exploration
    if (
        policy is None
        or arm != "primary"
        or live is None
        or not run.scenario_ids
        or ticket.brief_comment is None
        or type(policy.minutes) is not int
        or not 1 <= policy.minutes <= 2
        or type(policy.actions) is not int
        or not 1 <= policy.actions <= 3
        or not policy.journeys
        or not isinstance(qa.fixtures_load, str)
        or not qa.fixtures_load.strip()
    ):
        return None
    from lib.evidence.criteria import issue_criteria
    from lib.evidence.scenarios import from_plan

    plan = QaPlan.parse(ticket.brief_comment.body)
    if plan is None or not plan.checks:
        return None
    criteria = issue_criteria(ticket.issue_body)
    if criteria is not None and plan.edited((item.id, item.text) for item in criteria) is not None:
        return None
    allowed = frozenset(policy.journeys)
    existing_journeys = {journey.id for journey in plan.journeys} - {
        journey.id for journey in plan.journeys if journey.new
    }
    planned_by_id = {scenario.id: scenario for scenario in from_plan(plan).scenarios}
    live_by_id = {scenario.id: scenario for scenario in live.scenarios}
    live_new = frozenset(live.new)
    eligible_ids = {
        sid
        for index, check in enumerate(plan.checks, start=1)
        if (sid := f"qa-{index}") not in live_new
        and (scenario := live_by_id.get(sid)) is not None
        and (planned := planned_by_id.get(sid)) is not None
        and scenario in (planned, replace(planned, journeys=()))
        and check.journeys
        and all(journey in allowed and journey in existing_journeys for journey in check.journeys)
    }
    eligible = list(dict.fromkeys(sid for sid in run.scenario_ids if sid in eligible_ids))
    if not eligible:
        return None
    return {
        "minutes": policy.minutes,
        "actions": policy.actions,
        "action": "read",
        "consequences": [],
        "fixtures": [],
        "scenarios": eligible,
        "reset": qa.fixtures_load,
    }


@runtime_checkable
class QaPort(Protocol):
    def _app_may_post(self, comment: Comment, fields: Mapping[str, str]) -> bool: ...

    def _fresh_issue(self, ticket: TrackedTicket) -> TrackedTicket: ...

    def _generation(self, repo: str, ticket_id: str) -> int: ...

    def _handled_outcome(self, ticket: TrackedTicket, comment_id: str) -> str | None: ...

    def _is_handled(self, ticket: TrackedTicket, comment_id: str) -> bool: ...

    def _mark_handled(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        outcome: str,
    ) -> None: ...

    def _project_wake_detail(
        self,
        ticket: TrackedTicket,
        detail: str,
        *,
        question: str | None = None,
    ) -> str: ...

    def _queue_evidence_check(
        self,
        ticket: TrackedTicket,
        approve: Comment,
        *,
        head: str,
        review_round: int,
        report_id: str,
    ) -> tuple[bool, Comment | None]: ...

    def _record_job_event_once(self, job: Job, event: str, detail: str) -> None: ...

    def _registered_review_head(self, ticket: TrackedTicket, approved_head: str) -> str: ...

    def _trusted(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        expected_bot: str,
        *,
        role: str,
    ) -> bool: ...

    def _trusted_bots(self, comment: Comment) -> frozenset[str]: ...

    def _trusted_reviewer(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> bool: ...

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None: ...

    def _qa_knowledge(self, ticket: TrackedTicket) -> KnowledgeContext | None: ...

    def record_poll_error(
        self,
        repo: str,
        ticket_id: str,
        error: str | BaseException,
        detail: str | None = None,
        *,
        prefix: str = "",
    ) -> None: ...

    def record_poll_exception(
        self,
        repo: str,
        ticket_id: str,
        exc: BaseException,
        *,
        prefix: str = "",
    ) -> None: ...

    def wake_grok_once(
        self,
        ticket: TrackedTicket,
        *,
        reason: str,
        source_comment_id: str,
        detail: str,
        head: str | None = None,
        once_key: str | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class MixActivationInputs:
    saved_mix: SavedQaMix
    readiness: tuple[ProviderReadiness, ...]
    readers: tuple[ReaderSupport, ...]
    workers: tuple[WorkerSupport, ...]
    now: float


class QaMixSource(Protocol):
    def __call__(self, ticket: TrackedTicket) -> MixActivationInputs: ...


class QaFeatureMapSource(Protocol):
    def __call__(self, ticket: TrackedTicket) -> FeatureMap | None: ...


def _opt_in(mix: QaMix) -> ProjectMixOptIn:
    return ProjectMixOptIn(
        enabled=True,
        policy_revision=mix.revision,
        allowed_environments=dict(mix.environments),
        saved_version=mix.saved_version,
    )


class QaCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        qa_diff: QaDiff | None,
        qa_targets: QaTargets | None,
        port: QaPort,
        qa_mix: QaMixSource | None = None,
        qa_feature_map: QaFeatureMapSource | None = None,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.qa_diff = qa_diff
        self.qa_targets = qa_targets
        self.port = port
        self.qa_mix = qa_mix
        self.qa_feature_map = qa_feature_map

    def enqueue(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        *,
        head: str | None,
        review_round: int,
        trigger: QaTrigger = "review",
    ) -> None:
        qa = ticket.factory.qa
        if qa is None or head is None or (trigger == "review" and qa.gate != "block"):
            return
        try:
            self._decide(ticket, qa, comment, head, review_round)
        except Exception as exc:
            self.port.record_poll_exception(ticket.repo, ticket.ticket_id, exc)

    def _decide(
        self,
        ticket: TrackedTicket,
        qa: QaConfig,
        comment: Comment,
        head: str,
        review_round: int,
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            if connection.execute(
                "SELECT 1 FROM qa_runs WHERE repo = ? AND ticket_id = ? AND head = ? LIMIT 1",
                (*key, head),
            ).fetchone() or _waiver(connection, *key, head):
                return
            baseline = _prior(
                connection,
                "repo = ? AND ticket_id = ? AND head != ? AND result IN ('PASS', 'PARTIAL', 'FAIL')",
                (*key, head),
            )
        diff = self._head_diff(ticket, baseline.head if baseline else None, head)
        patch_id = diff.patch_id if diff is not None else None
        same_patch_pass = None
        if patch_id is not None:
            with self.connect() as connection:
                same_patch_pass = _prior(
                    connection,
                    "repo = ? AND ticket_id = ? AND head != ? AND result IN ('PASS', 'PARTIAL') AND patch_id = ?",
                    (*key, head, patch_id),
                )
        touched, lines = _under_paths(qa, diff)
        fresh = self.port._fresh_issue(ticket)
        live = self._live(fresh)
        live_ids = None if live is None else tuple(scenario.id for scenario in live.scenarios)
        has_policy = _has_lane_policy(qa)
        feature_map = self._feature_map(fresh) if has_policy and live_ids else None

        @cache
        def fresh_dispatch(run: Run, arm: str) -> _FreshDispatch:
            exploration = _exploration_request(fresh, qa, run, live, arm)
            lane_policy = _select_lane(
                fresh, qa, run, live, feature_map=feature_map, exploratory=exploration is not None,
            )
            return _FreshDispatch(exploration, lane_policy)

        reused_lane = cache(self._reused_lane)

        def covers(run_id: str, run: Run) -> bool:
            current = fresh_dispatch(run, "primary").lane_policy
            assert current is not None
            return _lane_covers(qa, reused_lane(run_id, str(current["policy"])), current)

        if has_policy and live_ids:
            full = Run("full", live_ids)
            if same_patch_pass and not covers(same_patch_pass.run_id, full):
                same_patch_pass = None
            if not same_patch_pass and baseline and not touched and not covers(baseline.run_id, full):
                baseline = None
        unpassed: tuple[str, ...] = ()
        if live_ids and not same_patch_pass and baseline and touched:
            unpassed = self._unpassed(ticket, live_ids, covers if has_policy else None)
        decision = decide_scope(
            ScopeInput(
                live_ids=live_ids,
                baseline=baseline,
                same_patch_pass=same_patch_pass,
                touched=touched,
                lines=lines,
                full_rerun_lines=qa.full_rerun_lines,
                unpassed=unpassed,
            )
        )
        base_commit = _base_commit(diff, ticket, head)
        targets, visual_gaps = (
            self._visual_targets(ticket, head, live, decision.scenario_ids)
            if isinstance(decision, Run)
            else ({}, ())
        )
        primary, assignment = self._primary(qa, ticket)
        generation = self.port._generation(ticket.repo, ticket.ticket_id)
        now = self.queue.now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if _waiver(connection, *key, head):
                connection.rollback()
                return
            if isinstance(decision, NoRun):
                connection.execute(
                    """
                    INSERT INTO qa_runs (
                        run_id, repo, ticket_id, head, patch_id, round, scope, runner, arm,
                        state, result, reason, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'none', ?, 'primary', 'reported', ?, ?, ?, ?)
                    """,
                    (
                        uuid.uuid4().hex, *key, head, patch_id, review_round, primary,
                        decision.result, decision.reason, now, now,
                    ),
                )
            else:
                for runner, arm in _arms(qa, primary):
                    self._queue_run(
                        connection, ticket, qa, comment, head, patch_id, review_round,
                        generation, decision, runner, arm, live, base_commit=base_commit,
                        targets=targets, visual_gaps=visual_gaps,
                        fresh_dispatch=fresh_dispatch(decision, arm),
                        assignment=assignment if arm == "primary" else None,
                    )
            connection.commit()

    def _feature_map(self, ticket: TrackedTicket) -> FeatureMap | None:
        if self.qa_feature_map is None:
            return None
        try:
            return self.qa_feature_map(ticket)
        except Exception as exc:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, f"qa-feature-map:{type(exc).__name__}")
            return None

    def _primary(
        self, qa: QaConfig, ticket: TrackedTicket, connection: sqlite3.Connection | None = None
    ) -> tuple[str, dict[str, object] | None]:
        if connection is None:
            with self.connect() as read:
                first = _first_dispatch(read, ticket)
        else:
            first = _first_dispatch(connection, ticket)
        if first is not None and (mixed := _mixed_runner(first.get("assignment"))) is not None:
            return mixed, first["assignment"]
        if first is None and qa.mix is not None and self.qa_mix is not None:
            if (activated := self._activate(qa, ticket, connection)) is not None:
                return activated
        try:
            assignment = decide_qa_runner(qa, ticket.repo, ticket.ticket_id)
        except ValueError as exc:
            self._poll_error(ticket, connection, f"qa-allocation:{type(exc).__name__}")
            assignment = None
        if assignment is None:
            return qa.runners[0].name, None
        return assignment.selected, assignment.record()

    def _activate(
        self, qa: QaConfig, ticket: TrackedTicket, connection: sqlite3.Connection | None
    ) -> tuple[str, dict[str, object]] | None:
        assert qa.mix is not None and self.qa_mix is not None
        try:
            inputs = self.qa_mix(ticket)
            preview = resolve_activation(
                repo=ticket.repo, ticket=ticket.ticket_id, qa=qa, saved_mix=inputs.saved_mix,
                opt_in=_opt_in(qa.mix), readiness=inputs.readiness, readers=inputs.readers,
                workers=inputs.workers, now=inputs.now,
            )
        except Exception as exc:
            self._poll_error(ticket, connection, f"qa-mix:error:{type(exc).__name__}")
            return None
        if preview.status == "mixed":
            assert preview.runner is not None and preview.assignment_record is not None
            return preview.runner, preview.assignment_record
        codes = ",".join(sorted({refusal.code for refusal in preview.refusals}))
        self._poll_error(ticket, connection, f"qa-mix:{preview.status}:{codes}")
        return None

    def _poll_error(self, ticket: TrackedTicket, connection: sqlite3.Connection | None, error: str) -> None:
        if connection is None:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, error)
        else:
            connection.execute(
                "INSERT INTO poll_errors (repo, ticket_id, error, recorded_at) VALUES (?, ?, ?, ?)",
                (ticket.repo.lower(), ticket.ticket_id, error, self.queue.now()),
            )

    def _head_diff(self, ticket: TrackedTicket, since: str | None, head: str) -> HeadDiff | None:
        if self.qa_diff is None:
            return None
        try:
            return self.qa_diff(ticket.repo, ticket.factory.base_branch, since, head)
        except Exception as exc:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, f"qa-diff:{type(exc).__name__}")
            return None

    def _visual_targets(
        self, ticket: TrackedTicket, head: str, live: LiveScenarios | None, scenario_ids: tuple[str, ...]
    ) -> tuple[dict[str, dict], tuple[dict, ...]]:
        wanted = _wanted_targets(live, scenario_ids)
        if not wanted:
            return {}, ()
        manifests = _manifests(ticket)
        if not manifests:
            missing = Gap("missing", "*", None, None, "no design reference names a visual target manifest")
            return _bound_targets((Resolution((), (missing,)),), wanted)
        if self.qa_targets is None:
            return {}, ()
        try:
            return _bound_targets(self.qa_targets(ticket.repo, head, manifests), wanted)
        except Exception as exc:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, f"qa-targets:{type(exc).__name__}")
            failed = Gap("inaccessible", "*", None, None, f"visual target probe failed: {type(exc).__name__}")
            return _bound_targets((Resolution((), (failed,)),), wanted)

    def _queue_run(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        qa: QaConfig,
        comment: Comment,
        head: str,
        patch_id: str | None,
        review_round: int,
        generation: int,
        run: Run,
        runner: str,
        arm: str,
        live: LiveScenarios | None,
        *,
        attempt: int = 1,
        dedupe_key: str | None = None,
        base_commit: str | None = None,
        targets: Mapping[str, dict] | None = None,
        visual_gaps: Sequence[dict] = (),
        exploration_ticket: TrackedTicket | None = None,
        fresh_dispatch: _FreshDispatch | None = None,
        lane_from: _LaneFrom | None = None,
        assignment: Mapping[str, object] | None = None,
        recovery: bool = False,
    ) -> Job:
        run_id = uuid.uuid4().hex
        retry = "" if attempt == 1 else f":attempt-{attempt}"
        chosen = [scenario for scenario in (live.scenarios if live else ()) if scenario.id in run.scenario_ids]
        payload: dict[str, object] = {
            "action": "qa",
            "head": head,
            "scope": run.scope,
            "runner": runner,
            "arm": arm,
            "scenarios": list(run.scenario_ids),
            "live": [
                {
                    "id": scenario.id,
                    "criterion": scenario.criterion,
                    "steps": scenario.steps,
                    "passes": scenario.passes,
                    "pack": scenario.pack,
                    "saves": list(scenario.saves),
                    **({"journeys": [{"id": j.id, "new": j.new} for j in scenario.journeys]} if scenario.journeys else {}),
                    **({"target": targets[scenario.id]} if targets and scenario.id in targets else {}),
                }
                for scenario in chosen
            ],
            "regression": [qa_id for qa_id in (live.regression if live else ()) if qa_id in run.scenario_ids],
            "new": [qa_id for qa_id in (live.new if live else ()) if qa_id in run.scenario_ids],
            "not_live": _not_live_payload(live),
            "run_id": run_id,
            "pr_number": ticket.pr_number,
        }
        if assignment is not None:
            payload["assignment"] = assignment
        if base_commit is not None:
            payload["base_commit"] = base_commit
        if visual_gaps:
            payload["visual_gaps"] = list(visual_gaps)
        if design_refs := _design_refs(ticket):
            payload["design_refs"] = list(design_refs)
        if (knowledge := self.port._qa_knowledge(ticket)) is not None:
            from lib.role_context import knowledge_record

            payload["knowledge"] = knowledge_record(knowledge)
        if fresh_dispatch is not None and lane_from is not None:
            raise ValueError("fresh_dispatch and lane_from are mutually exclusive")
        if fresh_dispatch is None:
            lane_ticket = exploration_ticket or ticket
            exploration = _exploration_request(lane_ticket, qa, run, live, arm)
            lane_policy = (
                _carried_lane(
                    lane_ticket,
                    qa,
                    run,
                    live,
                    lane_from.detail,
                    same_head=lane_from.same_head,
                    exploratory=exploration is not None,
                )
                if lane_from is not None
                else None
            )
        else:
            exploration = fresh_dispatch.exploration
            lane_policy = fresh_dispatch.lane_policy
        if lane_policy is not None:
            payload["lane_policy"] = lane_policy
        if exploration is not None:
            payload["exploration"] = exploration
        job = self.queue.enqueue_in_transaction(
            connection,
            JobRequest(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                action="qa",
                recipient=QA_RECIPIENT,
                source_comment_id=comment.id,
                timeout_seconds=qa.timeout_minutes * 60,
                generation=generation,
                attempt=attempt,
                head=head,
                detail=json.dumps(
                    payload,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            ),
            dedupe_key=(
                dedupe_key
                if dedupe_key is not None
                else f"qa:{_scope(ticket.repo, ticket.ticket_id)}:{run.scope}:{head}:{runner}:{arm}{retry}"
            ),
            recovery=recovery,
        )
        connection.execute(
            """
            INSERT INTO qa_runs (
                run_id, repo, ticket_id, head, patch_id, round, attempt, scope, runner, arm,
                job_id, state, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)
            """,
            (
                run_id, ticket.repo.lower(), ticket.ticket_id, head, patch_id, review_round,
                attempt, run.scope, runner, arm, job.id, self.queue.now(),
            ),
        )
        return job

    def _reused_lane(self, run_id: str, policy: str) -> _PriorLane:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT r.scope, r.reason, r.job_id, j.detail FROM qa_runs r LEFT JOIN jobs j ON j.id = r.job_id
                WHERE r.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row and row["scope"] == "none":
                row = self._carried_source(run_id, row["reason"] or "")
            if row is None or row["scope"] == "none":
                return None
            detail = _prior_detail(connection, row, "lane_policy")
            if detail is None:
                return None
            executed = lane_policy_event(connection, row["job_id"])
            if executed is not None and executed.get("policy") != policy:
                return None
            return _recorded_lane(detail) if "lane_policy" in detail else "unbound"

    def _unpassed(
        self, ticket: TrackedTicket, live_ids: tuple[str, ...], covers: Callable[[str, Run], bool] | None = None,
    ) -> tuple[str, ...]:
        with self.connect() as connection:
            reported = connection.execute(
                """
                SELECT run_id, comment_id FROM qa_runs
                WHERE repo = ? AND ticket_id = ? AND arm = 'primary'
                  AND state = 'reported' AND comment_id IS NOT NULL
                ORDER BY finished_at DESC, rowid DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        bodies = {comment.id: comment.body for comment in ticket.comments}
        latest: dict[str, bool] = {}
        for run_id, comment_id in reported:
            for qa_id, word in _scenario_rows(bodies.get(comment_id, "")):
                if qa_id in live_ids and qa_id not in latest:
                    latest[qa_id] = word == "Verified" and (
                        covers is None or covers(run_id, Run("targeted", (qa_id,)))
                    )
        return tuple(qa_id for qa_id in live_ids if not latest.get(qa_id))

    def _live(self, ticket: TrackedTicket) -> LiveScenarios | None:
        from lib.evidence.criteria import issue_criteria
        from lib.evidence.scenarios import LiveScenarios, NotLive, qa_scenarios

        criteria = issue_criteria(ticket.issue_body)
        found = qa_scenarios(
            ticket.brief_comment,
            criteria,
            [comment for comment in ticket.comments if self._trusted_builder_post(ticket, comment)],
        )
        if not isinstance(found, LiveScenarios) or not found.scenarios:
            return None
        if (
            ticket.brief_comment is not None
            and QaPlan.parse(ticket.brief_comment.body) is not None
            and criteria is not None
        ):
            covered = {scenario.criterion for scenario in found.scenarios} | {
                item.criterion for item in found.not_live
            }
            derived = tuple(
                NotLive(criterion.id, NOT_QA_REASON)
                for criterion in criteria
                if criterion.id not in covered
            )
            if derived:
                return replace(found, not_live=found.not_live + derived)
        return found

    def _trusted_builder_post(self, ticket: TrackedTicket, comment: Comment) -> bool:
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            return False
        return fields["kind"] in ("plan", "ready") and self.port._trusted(
            ticket, comment, fields, f"{ticket.factory.builder_harness}-bot", role="builder"
        )

    def record(
        self, ticket: TrackedTicket, comment: Comment, fields: dict[str, str]
    ) -> str:
        if not (
            fields.get("from") == ORCHESTRATOR
            and fields.get("role", "qa") == "qa"
            and ORCHESTRATOR in self.port._trusted_bots(comment)
            and self.port._app_may_post(comment, fields)
        ):
            return "qa-untrusted"
        head = fields["head"]
        current = head == ticket.current_head
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM qa_runs WHERE repo = ? AND ticket_id = ? AND comment_id = ?", (*key, comment.id)
            ).fetchone():
                connection.commit()
                return "qa-duplicate"
            row = _reported_run(connection, key, fields, comment.id, _qa_run_id(comment.body))
            if row is not None and row["runner"] == _GEMINI_LANE and not _mixed_gemini_run(connection, row):
                row = None
            outcome, state = _report_outcome(connection, row, current)
            if state is not None:
                connection.execute(
                    """
                    UPDATE qa_runs
                    SET state = ?, result = ?, cause = ?, comment_id = ?, finished_at = ?
                    WHERE run_id = ?
                    """,
                    (state, fields["result"], fields.get("cause"), comment.id, self.queue.now(), row["run_id"]),
                )
            connection.commit()
        return outcome

    def ruling(self, ticket: TrackedTicket, comment: Comment, command: SlashQa) -> str:
        target, args = "arm = 'primary'", ()
        if command.runner is not None:
            target, args = "lower(runner) = ?", (command.runner,)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"""
                SELECT run_id FROM qa_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND state = 'reported'
                  AND comment_id IS NOT NULL AND {target}
                ORDER BY finished_at DESC, rowid DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id, ticket.current_head, *args),
            ).fetchone()
            if row is not None:
                _set_ruling(connection, row["run_id"], command.ruling, comment.author, self.queue.now(),
                            command.reason)
            connection.commit()
        return "qa-ruling-no-run" if row is None else "qa-ruled"

    def follow(self, ticket: TrackedTicket) -> None:
        if ticket.factory.qa is None:
            return
        key = (ticket.repo.lower(), ticket.ticket_id)
        now = self.queue.now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT qa_runs.run_id, qa_runs.head, qa_runs.state, jobs.id AS job_id,
                       jobs.state AS job_state
                FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
                WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ?
                  AND qa_runs.state IN ('queued', 'running')
                """,
                key,
            ).fetchall()
            for row in rows:
                state, reason = _followed(row, ticket.current_head)
                if (state, reason) == (row["state"], None):
                    continue
                if reason == "new-head" and row["job_state"] == "queued":
                    cancel_queued(connection, row["job_id"], "qa-new-head", now)
                connection.execute(
                    """
                    UPDATE qa_runs SET state = ?, reason = ?, finished_at = ?
                    WHERE run_id = ?
                    """,
                    (state, reason, now if state == "cancelled" else None, row["run_id"]),
                )
            failed = connection.execute(
                """
                SELECT head, comment_id FROM qa_runs
                WHERE repo = ? AND ticket_id = ? AND arm = 'primary' AND state = 'reported'
                  AND result = 'FAIL' AND comment_id IS NOT NULL
                """,
                key,
            ).fetchall()
            passed = (
                connection.execute(
                    """
                    SELECT head, comment_id FROM qa_runs
                    WHERE repo = ? AND ticket_id = ? AND arm = 'primary' AND state = 'reported'
                      AND result IN ('PASS', 'PARTIAL') AND comment_id IS NOT NULL AND head = ?
                    """,
                    (*key, ticket.current_head),
                ).fetchall()
                if ticket.factory.qa.gate == "report" and ticket.current_head is not None
                else []
            )
            connection.commit()
        if ticket.factory.qa.gate != "block":
            self._wake_on_fail(ticket, failed)
        if ticket.factory.qa.gate == "report":
            self._check_on_pass(ticket, passed)

    def gate(
        self,
        ticket: TrackedTicket,
        verdict: str,
        head: str,
        *,
        since: float | None = None,
        approve_id: str | None = None,
    ) -> GateAction:
        qa = ticket.factory.qa
        if qa is None or qa.gate != "block":
            return Proceed()
        waited_out = since is not None and self.queue.now() - since >= qa.timeout_minutes * 60
        status = self.status(ticket, head)
        checked = (
            isinstance(status, Covered)
            and status.report_id is not None
            and (
                self.evidence(ticket, status.report_id).evidence_url is None
                or (
                    approve_id is not None
                    and self._evidence_checked(ticket, approve_id, head, status.report_id)
                )
            )
        )
        overruled = False
        if verdict == "APPROVE" and isinstance(status, Failed):
            with self.connect() as connection:
                overruled = _overrule_honored(connection, ticket, head, status.report_id)
        return decide_gate(
            verdict, status, waited_out=waited_out, checked=checked, overruled=overruled
        )

    def _evidence_checked(
        self, ticket: TrackedTicket, approve_id: str, head: str, report_id: str
    ) -> bool:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            if _approving_carried(connection, ticket, approve_id, report_id):
                return True
            return (
                connection.execute(
                    """
                    SELECT 1 FROM qa_evidence_approvals AS approval
                    JOIN handled_comments
                      ON handled_comments.repo = approval.repo
                     AND handled_comments.ticket_id = approval.ticket_id
                     AND handled_comments.comment_id = approval.comment_id
                     AND handled_comments.outcome = 'evidence-check-approved'
                    JOIN jobs ON jobs.id = approval.job_id
                    WHERE approval.repo = ? AND approval.ticket_id = ?
                      AND approval.report_id = ? AND jobs.head = ?
                    """,
                    (*key, report_id, head),
                ).fetchone()
                is not None
            )

    def record_evidence_approval(self, ticket: TrackedTicket, comment_id: str, job: sqlite3.Row) -> None:
        with self.connect() as connection:
            report_id = _carried_report(connection, job)
            if report_id is None:
                return
            connection.execute(
                "INSERT OR IGNORE INTO qa_evidence_approvals VALUES (?, ?, ?, ?, ?)",
                (ticket.repo.lower(), ticket.ticket_id, comment_id, job["id"], report_id),
            )
            connection.commit()

    def status(self, ticket: TrackedTicket, head: str) -> QaStatus:
        with self.connect() as connection:
            return _status(connection, ticket.repo.lower(), ticket.ticket_id, head)

    def awaits_report(self, connection: sqlite3.Connection, ticket: TrackedTicket) -> bool:
        """An open run at the current head, until qa.timeout_minutes after its job finished."""
        qa = ticket.factory.qa
        if qa is None:
            return False
        return (
            connection.execute(
                """
                SELECT 1 FROM qa_runs LEFT JOIN jobs ON jobs.id = qa_runs.job_id
                WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.head = ?
                  AND qa_runs.state IN ('queued', 'running')
                  AND COALESCE(jobs.finished_at, qa_runs.started_at) > ?
                """,
                (
                    ticket.repo.lower(), ticket.ticket_id, ticket.current_head,
                    self.queue.now() - qa.timeout_minutes * 60,
                ),
            ).fetchone()
            is not None
        )

    def retry(self, ticket: TrackedTicket, comment: Comment, head: str) -> None:
        qa = ticket.factory.qa
        assert qa is not None
        key = (ticket.repo.lower(), ticket.ticket_id)
        fresh = self.port._fresh_issue(ticket) if qa.exploration is not None or _has_lane_policy(qa) else ticket
        generation = self.port._generation(ticket.repo, ticket.ticket_id)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            last = connection.execute(
                """
                SELECT qa_runs.run_id, qa_runs.patch_id, qa_runs.round, qa_runs.attempt,
                       qa_runs.scope, qa_runs.runner, jobs.id AS job_id, jobs.detail
                FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
                WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.head = ?
                  AND qa_runs.arm = 'primary'
                ORDER BY qa_runs.rowid DESC LIMIT 1
                """,
                (*key, head),
            ).fetchone()
            detail = json.loads(job_detail.load_row(connection, last["job_id"], last["detail"]))
            scenarios = tuple(detail.get("scenarios") or ())
            live = _live_from_detail(detail)
            targets, visual_gaps = _preserved_visuals(detail)
            runner, assignment = _carried(detail, str(last["runner"]), qa)
            connection.execute(
                """
                UPDATE qa_runs SET state = 'cancelled', reason = 'env-retry'
                WHERE run_id = ? AND state = 'reported'
                """,
                (last["run_id"],),
            )
            resumed_before = connection.execute(
                """
                SELECT 1 FROM qa_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
                  AND reason = 'resumed-qa'
                LIMIT 1
                """,
                (*key, head),
            ).fetchone()
            self._queue_run(
                connection, ticket, qa, comment, head, last["patch_id"], int(last["round"]),
                generation, Run(last["scope"], scenarios), runner, "primary",
                live, attempt=int(last["attempt"]) + 1,
                dedupe_key=f"qa-retry:{last['run_id']}" if resumed_before is not None else None,
                base_commit=_preserved_base_commit(detail, ticket, head),
                targets=targets,
                visual_gaps=visual_gaps,
                exploration_ticket=fresh,
                lane_from=_LaneFrom(detail, True),
                assignment=assignment,
            )
            connection.commit()

    def resume_in_transaction(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        head: str | None,
        generation: int,
        dedupe_key: str,
    ) -> None:
        qa = ticket.factory.qa
        if qa is None or head is None:
            return
        key = (ticket.repo.lower(), ticket.ticket_id)
        last = connection.execute(
            """
            SELECT qa_runs.run_id, qa_runs.patch_id, qa_runs.round, qa_runs.attempt,
                   qa_runs.scope, qa_runs.runner, qa_runs.state, qa_runs.result, jobs.id AS job_id, jobs.detail
            FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
            WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.head = ?
              AND qa_runs.arm = 'primary'
            ORDER BY qa_runs.rowid DESC LIMIT 1
            """,
            (*key, head),
        ).fetchone()
        connection.execute(
            """
            UPDATE qa_runs SET state = 'cancelled', reason = 'resumed-qa'
            WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
              AND (
                  result = 'BLOCKED'
                  OR (state = 'reported' AND result = 'FAIL' AND cause = 'drift')
                  OR (state = 'cancelled' AND reason IN ('job-failed', 'job-cancelled', 'env-retry'))
              )
            """,
            (*key, head),
        )
        if last is None:
            return
        detail = json.loads(job_detail.load_row(connection, last["job_id"], last["detail"]))
        scenarios = tuple(detail.get("scenarios") or ())
        live = _live_from_detail(detail)
        targets, visual_gaps = _preserved_visuals(detail)
        runner, assignment = _carried(detail, str(last["runner"]), qa)
        # An explicit environment resume starts a new cycle. Automatic retries
        # and persisted experiment assignments keep their existing selection.
        if (
            last["state"] == "reported" and last["result"] == "BLOCKED"
            and qa.allocation is None and not qa.shootout and "assignment" not in detail
            and len(qa.runners) == 2 and {item.name for item in qa.runners} == {"claude-cloud", "cursor-cloud"}
            and last["runner"] == detail.get("runner") == qa.runners[1].name
        ):
            runner = qa.runners[0].name
        self._queue_run(
            connection,
            ticket,
            qa,
            comment,
            head,
            last["patch_id"],
            int(last["round"]),
            generation,
            Run(last["scope"], scenarios),
            runner,
            "primary",
            live,
            attempt=1,
            dedupe_key=dedupe_key,
            base_commit=_preserved_base_commit(detail, ticket, head),
            targets=targets,
            visual_gaps=visual_gaps,
            lane_from=_LaneFrom(detail, True),
            assignment=assignment,
        )

    def _resolve_rerun_plan(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        qa: QaConfig,
        head: str,
        row: sqlite3.Row,
        *,
        head_skipped: bool,
        head_patch_id: str | None,
        head_round: int | None,
    ) -> _RerunPlan | None:
        last = (
            None
            if head_skipped
            else connection.execute(
                """
                SELECT qa_runs.run_id, qa_runs.head, qa_runs.round,
                       qa_runs.attempt, qa_runs.scope, qa_runs.runner, jobs.id AS job_id, jobs.detail
                FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
                WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.arm = 'primary'
                ORDER BY CASE WHEN qa_runs.head = ? THEN 0 ELSE 1 END, qa_runs.rowid DESC
                LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchone()
        )
        if last is not None:
            detail = json.loads(job_detail.load_row(connection, last["job_id"], last["detail"]))
            scenarios = tuple(detail.get("scenarios") or ())
            if scenarios:
                live = _live_from_detail(detail)
                same_head = last["head"] == head
                targets, visual_gaps = _preserved_visuals(detail) if same_head else ({}, ())
                carried_runner, carried_assignment = _carried(detail, str(last["runner"]), qa)
                if same_head:
                    runner, assignment = carried_runner, carried_assignment
                elif carried_assignment is not None or qa.allocation is not None:
                    runner, assignment = self._primary(qa, ticket, connection)
                else:
                    runner, assignment = carried_runner, None
                return _RerunPlan(
                    run=Run(last["scope"], scenarios),
                    runner=runner,
                    assignment=assignment,
                    patch_id=head_patch_id,
                    review_round=head_round if head_round is not None else int(last["round"]),
                    attempt=int(last["attempt"]) + 1 if same_head else 1,
                    live=live,
                    base_commit=(
                        _preserved_base_commit(detail, ticket, head)
                        if same_head
                        else _base_commit(None, ticket, head)
                    ),
                    targets=targets,
                    visual_gaps=visual_gaps,
                    lane_from=_LaneFrom(detail, same_head),
                )
        live = self._live(ticket)
        live_ids = () if live is None else tuple(scenario.id for scenario in live.scenarios)
        if not live_ids:
            return None
        primary, assignment = self._primary(qa, ticket, connection)
        return _RerunPlan(
            run=Run("full", live_ids),
            runner=primary,
            assignment=assignment,
            patch_id=head_patch_id,
            review_round=head_round if head_round is not None else int(row["review_round"]),
            attempt=int(last["attempt"]) + 1 if last is not None and last["head"] == head else 1,
            live=live,
            base_commit=_base_commit(None, ticket, head),
        )

    def rerun_hold_in_transaction(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        row: sqlite3.Row,
    ) -> tuple[str, Job | None, str | None]:
        """Re-run primary live QA at the held PR's current head (E4-1 Re-run QA)."""
        qa = ticket.factory.qa
        head = ticket.current_head
        assert qa is not None and head is not None
        key = (ticket.repo.lower(), ticket.ticket_id)
        head_rows = connection.execute(
            """
            SELECT state, scope, reason, patch_id, round FROM qa_runs
            WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
            ORDER BY rowid DESC
            """,
            (*key, head),
        ).fetchall()
        if any(item["state"] in OPEN_STATES for item in head_rows):
            return "rejected-retry-job-active", None, None
        head_skipped = bool(
            head_rows
            and head_rows[0]["scope"] == "none"
            and head_rows[0]["reason"] in COVERED_NO_RUN_REASONS
        )
        head_patch_id = next(
            (item["patch_id"] for item in head_rows if item["patch_id"] is not None),
            None,
        )
        head_round = int(head_rows[0]["round"]) if head_rows else None
        plan = self._resolve_rerun_plan(
            connection,
            ticket,
            qa,
            head,
            row,
            head_skipped=head_skipped,
            head_patch_id=head_patch_id,
            head_round=head_round,
        )
        if plan is None:
            return REJECTED_QA_NO_SCENARIOS, None, None
        if plan.attempt not in JOB_ATTEMPTS:
            return "rejected-retry-attempt-limit", None, None
        connection.execute(
            """
            UPDATE qa_runs
            SET state = 'cancelled',
                reason = CASE
                    WHEN reason LIKE 'carried:%' THEN 'rerun-qa:' || reason
                    ELSE 'rerun-qa'
                END
            WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
              AND state = 'reported'
            """,
            (*key, head),
        )
        job = self._queue_run(
            connection,
            ticket,
            qa,
            comment,
            head,
            plan.patch_id,
            plan.review_round,
            int(row["generation"]),
            plan.run,
            plan.runner,
            "primary",
            plan.live,
            assignment=plan.assignment,
            attempt=plan.attempt,
            dedupe_key=f"qa-rerun:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}",
            base_commit=plan.base_commit,
            targets=plan.targets,
            visual_gaps=plan.visual_gaps,
            lane_from=plan.lane_from,
        )
        return "queued-rerun-qa", job, "awaiting-ok"

    def recover_primary_in_transaction(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        row: sqlite3.Row,
        view: HoldView | None,
    ) -> tuple[str, Job | None, str | None]:
        qa = ticket.factory.qa
        body = parse_comment(comment.body).body
        run_ids = _recovery_run_ids(body)
        bound = fields.get("head") or ""
        if (
            body.count(RECOVERY_MARKER) != 1
            or "**Re-run QA**" in body
            or len(run_ids) != 1
            or len(_QA_RUN_MENTION.findall(body)) != 1
            or not _FULL_SHA.fullmatch(bound)
            or qa is None
        ):
            return "rejected-recovery-malformed", None, None
        if view is None:
            return "rejected-recovery-not-held", None, None
        key = (ticket.repo.lower(), ticket.ticket_id)
        hold = connection.execute(
            "SELECT head, approver, reasons, changed_at FROM ship_holds WHERE repo = ? AND ticket_id = ?", key
        ).fetchone()
        if (
            (fields.get("from"), fields.get("role")) != ("approver", "approver")
            or hold is None
            or not view.author_allowed
        ):
            return "rejected-recovery-author", None, None
        if bound != ticket.current_head or bound != hold["head"]:
            return "rejected-recovery-stale-head", None, None
        decision = view.decision
        if (
            not decision.blocks
            or decision.unread is not None
            or ",".join(decision.reasons) != hold["reasons"]
            or view.approver != hold["approver"]
            or (hold["changed_at"] is not None and hold["changed_at"] >= comment.created_at)
        ):
            return "rejected-recovery-hold-changed", None, None
        head_rows = connection.execute(
            """
            SELECT qa_runs.run_id, qa_runs.patch_id, qa_runs.round, qa_runs.attempt, qa_runs.scope,
                   qa_runs.runner, qa_runs.arm, qa_runs.state, qa_runs.result, qa_runs.cause,
                   jobs.id AS job_id, jobs.detail
            FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
            WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.head = ?
            ORDER BY qa_runs.rowid DESC
            """,
            (*key, bound),
        ).fetchall()
        primary = [item for item in head_rows if item["arm"] == "primary"]
        if any(item["state"] in OPEN_STATES for item in primary):
            return "rejected-retry-job-active", None, None
        if not primary or primary[0]["run_id"] != run_ids[0]:
            return "rejected-recovery-stale-attempt", None, None
        failed = primary[0]
        if int(failed["attempt"]) >= QA_RECOVERY_ATTEMPT or connection.execute(
            """
            SELECT 1 FROM ticket_retries JOIN jobs ON jobs.id = ticket_retries.job_id
            WHERE ticket_retries.repo = ? AND ticket_retries.ticket_id = ?
              AND ticket_retries.outcome = 'queued-primary-recovery' AND jobs.head = ?
            """,
            (*key, bound),
        ).fetchone():
            return "rejected-recovery-spent", None, None
        if (refusal := self._recovery_evidence(connection, failed)) is not None:
            return refusal, None, None
        detail = json.loads(job_detail.load_row(connection, failed["job_id"], failed["detail"]))
        lane_bases = connection.execute(
            "SELECT DISTINCT base_commit FROM qa_lanes WHERE run_id = ?", (failed["run_id"],)
        ).fetchall()
        runner = qa.runners[0].name
        environments = {item.name: item.environment for item in qa.runners}
        if (
            qa.allocation is not None
            or qa.shootout
            or len(primary) != len(head_rows)
            or "assignment" in detail
            or detail.get("runner") != failed["runner"]
            or {item.name for item in qa.runners} != _CLOUD_PAIR
            or len(qa.runners) != 2
            or runner == failed["runner"]
            or environments[runner] != environments[failed["runner"]]
            or len(lane_bases) != 1
        ):
            return "rejected-recovery-ineligible", None, None
        connection.execute(
            "UPDATE qa_runs SET state = 'cancelled', reason = 'rerun-qa:primary-recovery' WHERE run_id = ?",
            (failed["run_id"],),
        )
        targets, visual_gaps = _preserved_visuals(detail)
        job = self._queue_run(
            connection,
            ticket,
            qa,
            comment,
            bound,
            failed["patch_id"],
            int(failed["round"]),
            int(row["generation"]),
            Run(failed["scope"], tuple(detail.get("scenarios") or ())),
            runner,
            "primary",
            _live_from_detail(detail),
            attempt=int(failed["attempt"]) + 1,
            recovery=True,
            dedupe_key=f"qa-recover:{_scope(ticket.repo, ticket.ticket_id)}:{failed['run_id']}",
            base_commit=_preserved_base_commit(
                {**detail, "base_commit": detail.get("base_commit") or lane_bases[0]["base_commit"]}, ticket, bound
            ),
            targets=targets,
            visual_gaps=visual_gaps,
            lane_from=_LaneFrom(detail, True),
        )
        return "queued-primary-recovery", job, "awaiting-ok"

    def _recovery_evidence(self, connection: sqlite3.Connection, failed: sqlite3.Row) -> str | None:
        if (
            failed["state"] != "reported"
            or failed["result"] != "BLOCKED"
            or failed["cause"] is not None
            or failed["scope"] == "none"
        ):
            return "rejected-recovery-not-refused"
        if connection.execute(
            "SELECT 1 FROM job_events WHERE job_id = ? AND event IN ('qa-requeued', 'qa-runner-moved')",
            (failed["job_id"],),
        ).fetchone():
            return "rejected-recovery-not-refused"
        lanes = connection.execute(
            """
            SELECT lane_id, attempt, runner, state, reason, agent_id, agent_url
            FROM qa_lanes WHERE run_id = ?
            """,
            (failed["run_id"],),
        ).fetchall()
        if not lanes:
            return "rejected-recovery-no-proof"
        recorder = ProgressRecorder(self.queue.path.parent / "qa-progress", log=lambda _: None)
        for lane in lanes:
            if (
                lane["runner"] != failed["runner"]
                or lane["state"] != "gap"
                or lane["reason"] != _REFUSED_LAUNCH
                or lane["agent_id"]
                or lane["agent_url"]
            ):
                return "rejected-recovery-not-refused"
            progress = recorder.load(
                Attempt(lane["lane_id"], failed["run_id"], int(lane["attempt"]), failed["runner"])
            )
            if progress.reached is None and progress.launch_failure is None:
                return "rejected-recovery-no-proof"
            if (
                progress.reached != Milestone.LAUNCH_CALLED
                or progress.launch_failure != LaunchFailureClass.WORKSPACE_REFUSED
            ):
                return "rejected-recovery-not-refused"
        return None

    def park(self, ticket: TrackedTicket, comment: Comment, head: str) -> None:
        self.pause(ticket, comment, head)
        message = (
            f"waiting-max-qa: QA at {head} failed on its environment {ENV_RETRIES + 1} times; "
            f"the APPROVE {_comment_link(comment)} waits for Max"
        )
        with self.connect() as connection:
            resumed_by = _resumed_by(connection, ticket.repo, ticket.ticket_id, head)
        source_comment_id, once_key = comment.id, head
        if resumed_by is not None:
            source_comment_id, once_key = resumed_by, f"{head}:{resumed_by}"
            link = next(
                (_comment_link(item) for item in ticket.comments if item.id == resumed_by),
                f"comment:{resumed_by}",
            )
            message += f" after the resume {link}"
        detail = json.loads(self.port._project_wake_detail(ticket, message))
        detail["diagnosis"] = asdict(self.diagnose(ticket, head=head))
        self.port.wake_grok_once(
            ticket,
            reason="qa-env-failed",
            source_comment_id=source_comment_id,
            detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
            head=head,
            once_key=once_key,
        )

    def pause(self, ticket: TrackedTicket, comment: Comment, head: str) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT workflow_state, generation FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if row is None:
                return
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "waiting-max",
                source="waiting-max-qa",
                at=self.queue.now(),
                also={
                    "paused_action": "qa",
                    "paused_recipient": QA_RECIPIENT,
                    "paused_head": head,
                    "paused_generation": row["generation"],
                    "paused_qa_state": row["workflow_state"],
                    "paused_question_id": comment.id,
                },
                guard="workflow_state IN ('review', 'awaiting-ok', 'fixing', 'merge-queue', 'waiting-external')",
            )
            connection.commit()
        self.port._write_state_label(ticket, "waiting-max")

    def waive(self, ticket: TrackedTicket, comment: Comment, command: SlashQaWaive) -> str:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT workflow_state, paused_action, paused_head, paused_evidence_state, paused_qa_state
                FROM ticket_state WHERE repo = ? AND ticket_id = ?
                """,
                key,
            ).fetchone()
            if row is None or row["workflow_state"] != "waiting-max":
                connection.rollback()
                return "rejected-qa-waive-not-paused"
            if row["paused_evidence_state"] is not None:
                connection.rollback()
                return "rejected-qa-waive-evidence-check"
            if row["paused_action"] != "qa":
                connection.rollback()
                return "rejected-qa-waive-not-qa-pause"
            head = matching_head(command.head, ticket.current_head)
            if head is None or matching_head(command.head, row["paused_head"]) is None:
                connection.rollback()
                return "rejected-qa-waive-other-head"
            status = _status(connection, *key, head)
            if isinstance(status, Running):
                connection.rollback()
                return "rejected-qa-waive-qa-running"
            if isinstance(status, Drifted):
                connection.rollback()
                return "rejected-qa-waive-drift"
            if not isinstance(status, EnvFailed) or status.failures <= ENV_RETRIES:
                connection.rollback()
                return "rejected-qa-waive-not-parked"

            now = self.queue.now()
            connection.execute(
                """
                INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (*key, head, comment.id, comment.author, now, command.reason),
            )
            resumed = row["paused_qa_state"] or "review"
            write_workflow_state(
                connection,
                *key,
                resumed,
                source="qa-waived",
                at=now,
                also=PAUSE_CLEARS,
                guard="workflow_state = 'waiting-max' AND paused_action = 'qa' AND paused_evidence_state IS NULL",
            )
            connection.commit()
        self.port._write_state_label(ticket, resumed)
        return "qa-waived"

    def cancel_open(self, ticket: TrackedTicket, reason: str) -> None:
        now = self.queue.now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT qa_runs.run_id, jobs.id AS job_id, jobs.state AS job_state
                FROM qa_runs LEFT JOIN jobs ON jobs.id = qa_runs.job_id
                WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ?
                  AND qa_runs.state IN ('queued', 'running')
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
            for row in rows:
                if row["job_state"] == "queued":
                    cancel_queued(connection, row["job_id"], f"qa-{reason}", now)
                connection.execute(
                    "UPDATE qa_runs SET state = 'cancelled', reason = ?, finished_at = ? WHERE run_id = ?",
                    (reason, now, row["run_id"]),
                )
            connection.commit()

    def _diagnosis_inputs(
        self, ticket: TrackedTicket, head: str, report_id: str | None,
    ) -> tuple[sqlite3.Row | None, dict, list[sqlite3.Row]]:
        key = (ticket.repo.lower(), ticket.ticket_id)
        where = "r.comment_id = ?" if report_id is not None else (
            "r.head = ? AND r.arm = 'primary' AND r.state != 'stale'"
        )
        with self.connect() as connection:
            run = connection.execute(
                f"""
                SELECT r.*, j.detail FROM qa_runs r LEFT JOIN jobs j ON j.id = r.job_id
                WHERE r.repo = ? AND r.ticket_id = ? AND {where} ORDER BY r.rowid DESC LIMIT 1
                """,
                (*key, report_id if report_id is not None else head),
            ).fetchone()
            if run and run["scope"] == "none" and run["reason"]:
                run = self._carried_source(run["run_id"], run["reason"]) or run
            if not run:
                return None, {}, []
            detail = job_detail.as_object(job_detail.load_row(connection, run["job_id"], run["detail"])) or {}
            rows = connection.execute(
                "SELECT * FROM qa_lanes WHERE run_id = ? ORDER BY slice, attempt", (run["run_id"],)
            )
            latest = {row["slice"]: row for row in rows}
            return run, detail, list(latest.values())

    def diagnose(
        self, ticket: TrackedTicket, *, head: str, report_id: str | None = None,
        focus: Literal["auto", "drift"] = "auto",
    ) -> QaDiagnosis:
        run, detail, lanes = self._diagnosis_inputs(ticket, head, report_id)
        if run:
            report_id = run["comment_id"]
        report = next((comment for comment in ticket.comments if comment.id == report_id), None)
        body = report.body if report else ""
        if run:
            fields = dict(run)
        else:
            try:
                fields = parse_comment(body).as_dict()
            except HandoffError:
                fields = {}
        head = fields.get("head") or head
        evidence = _EVIDENCE.search(body)
        source = QaDiagnosisSource(
            run_id=fields.get("run_id") or _qa_run_id(body),
            attempt=int(fields["attempt"]) if fields.get("attempt") else None,
            runner=fields.get("runner"),
            arm=fields.get("arm"),
            comment_id=report_id,
            link=_comment_link(report) if report else None,
            evidence_link=evidence.group(1) if evidence else None,
        )
        live = {item["id"]: item for item in detail.get("live", [])}
        drift = focus == "drift" or (fields.get("cause") == "drift" and not _tagged(body, "blocking"))
        if lanes:
            candidates = _lane_scenarios(lanes, detail, fields["evidence_dir"], head)
            target = min(candidates, key=lambda item: _lane_priority(item, drift))
            scenario = target.scenario
            source = replace(source, lane=target.row["lane_no"])
            criterion = target.entry.get("criterion")
            pack = live.get(scenario, {}).get("pack")
            attribution, observed = _lane_attribution(target, candidates, pack, detail, drift, body)
        else:
            attribution, observed = _report_attribution(body, fields.get("result"), fields.get("reason"), drift)
            word = "Drift" if drift else "Failed"
            rows = _scenario_rows(body)
            match = re.search(r"\bqa-\d+\b", observed)
            scenario = match.group() if match else next(
                (sid for sid, value in rows if value == word), None
            )
            if not scenario and fields.get("result") == "BLOCKED":
                scenario = next((sid for sid, value in rows if value is None), None)
            if not scenario and len(detail.get("scenarios", [])) == 1:
                scenario = detail["scenarios"][0]
            criterion = None
        if not isinstance(criterion, str) or not criterion.strip():
            criterion = live.get(scenario, {}).get("criterion")
        if not criterion:
            match = re.search(rf"\b{scenario}\b[^\n]*?\b(ac-\d+)\b" if scenario else r"\b(ac-\d+)\b", body)
            criterion = match.group(1) if match else None
        check = _next_check(attribution.cause, ticket, scenario or criterion or "QA", head, source)
        return QaDiagnosis(head, criterion, scenario, redact(observed), attribution, source, check)

    def fix(self, ticket: TrackedTicket, report_id: str) -> QaFix:
        diagnosis = self.diagnose(ticket, head=ticket.current_head or "", report_id=report_id)
        report = next((comment for comment in ticket.comments if comment.id == report_id), None)
        return QaFix(
            diagnosis.source.link or f"comment:{report_id}",
            diagnosis.source.evidence_link,
            tuple(qa_id for qa_id, word in _scenario_rows(report.body if report else "") if word == "Failed"),
            diagnosis,
        )

    def evidence(self, ticket: TrackedTicket, report_id: str) -> QaEvidence:
        report = next((comment for comment in ticket.comments if comment.id == report_id), None)
        result: str | None = None
        if report is not None:
            try:
                fields = parse_comment(report.body).as_dict()
            except HandoffError:
                fields = {}
            if fields.get("kind") == "qa" and fields.get("result") in _QA_RESULTS:
                result = fields["result"]
        if result is None:
            with self.connect() as connection:
                row = connection.execute(
                    "SELECT result FROM qa_runs WHERE repo = ? AND ticket_id = ? "
                    "AND comment_id = ? ORDER BY rowid DESC LIMIT 1",
                    (ticket.repo.lower(), ticket.ticket_id, report_id),
                ).fetchone()
            if row is not None and row["result"] in _QA_RESULTS:
                result = str(row["result"])
        report_url: str | None = None
        if report is not None and report.url is not None and _HTTPS_URL.fullmatch(report.url):
            report_url = report.url
        elif (pull := action_pull_number(ticket)) and ticket.repo:
            candidate = f"https://github.com/{ticket.repo}/pull/{pull}#issuecomment-{report_id}"
            if _HTTPS_URL.fullmatch(candidate):
                report_url = candidate
        match = _EVIDENCE.search(report.body) if report is not None else None
        evidence_url = match.group(1) if match is not None and _HTTPS_URL.fullmatch(match.group(1)) else None
        return QaEvidence(report_id=report_id, result=result, report_url=report_url, evidence_url=evidence_url)

    def wake_skill_drift(self, ticket: TrackedTicket, report_id: str, head: str) -> None:
        report = next((comment for comment in ticket.comments if comment.id == report_id), None)
        drift = () if report is None else _tagged(report.body, "drift")
        if not drift:
            return
        qa = ticket.factory.qa
        assert qa is not None
        verify = qa.verify
        evidence = _EVIDENCE.search(report.body)
        self.port.wake_grok_once(
            ticket,
            reason="qa-skill-drift",
            source_comment_id=report.id,
            detail=json.dumps(
                {
                    "project_bot": ticket.grok_bot,
                    "head": head,
                    "verify": verify,
                    "drift": list(drift),
                    "diagnosis": asdict(self.diagnose(ticket, head=head, report_id=report_id, focus="drift")),
                    "evidence_link": evidence.group(1) if evidence else None,
                    "link": _comment_link(report),
                    "ask": (
                        f"run maintain-verification-skill on the verify skill {verify} at the base branch "
                        f"{ticket.factory.base_branch}; the product needs no change for these scenarios"
                    ),
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
            head=head,
            once_key=report.id,
        )

    def _wake_on_fail(self, ticket: TrackedTicket, failed: list[sqlite3.Row]) -> None:
        comments = {comment.id: comment for comment in ticket.comments}
        for row in failed:
            report = comments.get(row["comment_id"])
            if report is None:
                continue
            self.wake_skill_drift(ticket, report.id, row["head"])
            if self._approving_verdict(ticket, row["head"]) is None:
                continue
            blocking = next(iter(_tagged(report.body, "blocking")), None)
            if blocking is None:
                continue
            evidence = _EVIDENCE.search(report.body)
            self.port.wake_grok_once(
                ticket,
                reason="qa-failed",
                source_comment_id=report.id,
                detail=json.dumps(
                    {
                        "project_bot": ticket.grok_bot,
                        "head": row["head"],
                        "finding": blocking,
                        "diagnosis": asdict(self.diagnose(ticket, head=row["head"], report_id=report.id)),
                        "evidence_link": evidence.group(1) if evidence else None,
                        "link": _comment_link(report),
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                head=row["head"],
                once_key=report.id,
            )

    def _check_on_pass(self, ticket: TrackedTicket, passed: list[sqlite3.Row]) -> None:
        if not passed or not ticket.pr_number or ticket.merged or ticket.closed:
            return
        with self.connect() as connection:
            state = connection.execute(
                "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if state is not None and state["workflow_state"] in TERMINAL_STATES:
                return
        for row in passed:
            approves = self._approving_verdicts(ticket, row["head"])
            if not approves:
                continue
            if self.evidence(ticket, row["comment_id"]).evidence_url is None:
                continue
            approve = approves[0]
            if self._evidence_checked(ticket, approve.id, row["head"], row["comment_id"]):
                continue
            with self.connect() as connection:
                if any(
                    _approving_carried(connection, ticket, item.id, row["comment_id"])
                    for item in approves[1:]
                ):
                    continue
            review_round = _round_number(parse_comment(approve.body).as_dict().get("round")) or 1
            try:
                self.port._queue_evidence_check(
                    ticket,
                    approve,
                    head=row["head"],
                    review_round=review_round,
                    report_id=row["comment_id"],
                )
            except RouteError:
                continue

    def _approving_verdicts(self, ticket: TrackedTicket, head: str) -> list[Comment]:
        found: list[Comment] = []
        for comment in sorted(ticket.comments, key=_comment_order, reverse=True):
            if comment.edited_at is not None:
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if (
                fields["kind"] == "verdict"
                and fields.get("verdict") == "APPROVE"
                and not _is_evidence_check_approve(fields)
                and self.port._trusted_reviewer(ticket, comment, fields)
                and self._approves_head(ticket, fields.get("head"), head)
                and _accepted_approve(self.port._handled_outcome(ticket, comment.id))
            ):
                with self.connect() as connection:
                    if _evidence_job_owns_handoff(
                        connection, ticket.repo, ticket.ticket_id, comment.id
                    ):
                        continue
                found.append(comment)
        return found

    def _approves_head(self, ticket: TrackedTicket, approved: str | None, head: str) -> bool:
        if not approved:
            return False
        try:
            return self.port._registered_review_head(ticket, approved) == head
        except ValueError:
            return False

    def _approving_verdict(self, ticket: TrackedTicket, head: str) -> Comment | None:
        return next(iter(self._approving_verdicts(ticket, head)), None)

    def record_unhandled(self, ticket: TrackedTicket) -> None:
        for comment in ticket.comments:
            if comment.edited_at is not None or self.port._is_handled(ticket, comment.id):
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if fields["kind"] == "qa":
                self.port._mark_handled(ticket, comment.id, self.record(ticket, comment, fields))

    def _carried_source(self, run_id: str, reason: str) -> sqlite3.Row | None:
        seen = {run_id}
        current_reason = reason.removeprefix("rerun-qa:")
        last_source: sqlite3.Row | None = None
        with self.connect() as connection:
            while current_reason.startswith("carried:"):
                source_id = current_reason.removeprefix("carried:")
                if not source_id or source_id in seen:
                    break
                seen.add(source_id)
                source = connection.execute(
                    """
                    SELECT r.*, j.detail FROM qa_runs r LEFT JOIN jobs j ON j.id = r.job_id
                    WHERE r.run_id = ?
                    """,
                    (source_id,),
                ).fetchone()
                if source is None:
                    break
                last_source = source
                if source["scope"] != "none":
                    return source
                current_reason = (source["reason"] or "").removeprefix("rerun-qa:")
        return last_source

    def visual_hold(self, ticket: TrackedTicket) -> bool:
        qa = ticket.factory.qa
        if qa is None or not qa.visual_hold:
            return False
        self.record_unhandled(ticket)
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT run_id, visual, evidence_dir FROM qa_runs
                WHERE repo = ? AND ticket_id = ? AND arm = 'primary'
                  AND (
                      state = 'reported'
                      OR (state = 'cancelled' AND (reason = 'rerun-qa' OR reason LIKE 'rerun-qa:carried:%'))
                  )
                  AND result IN ('PASS', 'PARTIAL') AND evidence_dir IS NOT NULL
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
            if any(row["visual"] for row in rows):
                return True
            found = [row["run_id"] for row in rows if has_visual_evidence(Path(row["evidence_dir"]))]
            if not found:
                return False
            connection.executemany(
                "UPDATE qa_runs SET visual = 1 WHERE run_id = ?", [(run_id,) for run_id in found]
            )
            connection.commit()
        return True

    def held(
        self, ticket: TrackedTicket, head: str, visual: bool
    ) -> dict[str, object] | None:
        qa = ticket.factory.qa
        assert qa is not None
        self.record_unhandled(ticket)
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT run_id, scope, state, result, reason, comment_id, started_at, visual
                FROM qa_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
                ORDER BY rowid DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchone()
            waiver = _waiver(connection, ticket.repo.lower(), ticket.ticket_id, head)
            visual_source = (
                connection.execute(
                    """
                    SELECT run_id, scope, state, result, reason, comment_id, started_at, visual
                    FROM qa_runs
                    WHERE repo = ? AND ticket_id = ? AND arm = 'primary' AND visual = 1
                      AND state = 'reported' AND comment_id IS NOT NULL
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                ).fetchone()
                if visual
                else None
            )
        if waiver is not None and (row is None or row["state"] not in OPEN_STATES):
            note = f": {waiver['reason']}" if waiver["reason"] else ""
            return {
                "result": None,
                "reason": "qa-waived",
                "author": waiver["author"],
                "note": waiver["reason"],
                "summary": f"QA waived by {waiver['author']} at {head[:7]}{note}.",
            }
        if row is not None and row["scope"] == "none":
            reason = (row["reason"] or "").removeprefix("rerun-qa:")
            if reason.startswith("carried:"):
                source = self._carried_source(row["run_id"], reason)
                if source is not None and source["state"] == "reported" and source["comment_id"] is not None:
                    row = source
        if visual_source is not None and not (
            row is not None
            and (
                row["state"] in OPEN_STATES
                or row["visual"]
                or (row["state"] == "reported" and row["result"] not in ("PASS", "PARTIAL"))
            )
        ):
            row = visual_source
        if row is None:
            return {"result": None, "reason": "no-qa-run", "summary": "No QA run: no-qa-run."}
        if row["scope"] == "none":
            return {
                "result": row["result"],
                "reason": row["reason"],
                "summary": f"No QA run: {row['reason']}.",
            }
        if row["state"] in OPEN_STATES and self.queue.now() < (
            row["started_at"] + qa.timeout_minutes * 60
        ):
            return None
        if row["state"] == "reported":
            report = next(
                (comment for comment in ticket.comments if comment.id == row["comment_id"]),
                Comment(id=row["comment_id"], author="", body="", created_at=0.0),
            )
            rows = _scenario_rows(report.body)
            passed = sum(word == "Verified" for _qa_id, word in rows)
            evidence = _EVIDENCE.search(report.body)
            link = evidence.group(1) if evidence else _comment_link(report)
            detail: dict[str, object] = {
                "result": row["result"],
                "passed": passed,
                "total": len(rows),
                "evidence_link": link,
                "summary": (
                    f"QA {row['result']}: {passed} of {len(rows)} scenarios passed. "
                    f"Evidence: {link}"
                ),
            }
            if row["result"] in ("FAIL", "BLOCKED"):
                detail["diagnosis"] = asdict(self.diagnose(ticket, head=head, report_id=row["comment_id"]))
            return detail
        reason = row["reason"] if row["state"] == "cancelled" and row["reason"] else "timeout"
        return {
            "result": None,
            "reason": reason,
            "summary": f"QA did not finish ({reason}).",
        }

    def job_failed(self, job: Job) -> None:
        now = self.queue.now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE qa_runs SET state = 'cancelled', reason = 'job-failed', finished_at = ?
                WHERE job_id = ? AND state IN ('queued', 'running')
                """,
                (now, job.id),
            )
            connection.commit()
        self.port._record_job_event_once(job, "qa-no-retry", "a qa job is never retried")
        self.queue.mark_failure_handled(job.id)


def _followed(row: sqlite3.Row, current_head: str | None) -> tuple[str, str | None]:
    if current_head is not None and row["head"] != current_head:
        return "cancelled", "new-head"
    if row["job_state"] == "cancelled":
        return "cancelled", "job-cancelled"
    if row["job_state"] in ("running", "queued"):
        return row["job_state"], None
    return row["state"], None


def rule_run(
    connection: sqlite3.Connection, run_id: str, *, ruling: str, by: str, at: float, reason: str | None,
    request_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Rule one run by id, of any arm and ticket state: (previous ruling, error)."""
    connection.execute("BEGIN IMMEDIATE")
    row = connection.execute("SELECT state, ruling FROM qa_runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        error = "no-run"
    elif row[0] != "reported":
        error = "not-reported"
    else:
        error = None
        _set_ruling(connection, run_id, ruling, by, at, reason, request_id)
    connection.commit()
    return (None if row is None else row[1]), error


def _set_ruling(
    connection: sqlite3.Connection, run_id: str, ruling: str, by: str, at: float, reason: str | None,
    request_id: str | None = None,
) -> None:
    connection.execute(
        "UPDATE qa_runs SET ruling = ?, ruled_by = ?, ruled_at = ?, ruling_reason = ?, ruling_request = ?"
        " WHERE run_id = ?",
        (ruling, by, at, reason, request_id, run_id),
    )


def record_runner_moved(connection: sqlite3.Connection, run_id: str, runner: str) -> None:
    connection.execute("UPDATE qa_runs SET runner = ? WHERE run_id = ?", (runner, run_id))


def record_stale(connection: sqlite3.Connection, run_id: str, now: float) -> None:
    connection.execute(
        """
        UPDATE qa_runs SET state = 'stale', reason = 'head-moved', finished_at = ?
        WHERE run_id = ? AND state IN ('queued', 'running')
        """,
        (now, run_id),
    )


def _status(connection: sqlite3.Connection, repo: str, ticket_id: str, head: str) -> QaStatus:
    rows = connection.execute(
        """
        SELECT state, result, cause, reason, comment_id FROM qa_runs
        WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
        ORDER BY rowid DESC
        """,
        (repo, ticket_id, head),
    ).fetchall()
    if any(row["state"] in OPEN_STATES for row in rows):
        return Running()
    if _waiver(connection, repo, ticket_id, head):
        return Covered()
    if not rows:
        return Missing()
    row = rows[0]
    report_id, cause, carried = row["comment_id"], row["cause"], row["reason"] or ""
    while row["result"] == "FAIL" and report_id is None and carried.startswith("carried:"):
        source = connection.execute(
            "SELECT comment_id, cause, reason FROM qa_runs WHERE run_id = ?",
            (carried.removeprefix("carried:"),),
        ).fetchone()
        if source is None:
            break
        report_id, cause, carried = source["comment_id"], source["cause"], source["reason"] or ""
    match (row["state"], row["result"]):
        case ("reported", "PASS" | "PARTIAL"):
            return Covered(row["comment_id"])
        case ("reported", None) if row["reason"] in COVERED_NO_RUN_REASONS:
            return Covered()
        case ("reported", "FAIL") if cause == "drift":
            return Drifted(report_id or "")
        case ("reported", "FAIL"):
            return Failed(report_id or "")
        case _:
            return EnvFailed(sum(_env_failure(item) for item in rows))


def _waiver(connection: sqlite3.Connection, repo: str, ticket_id: str, head: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT author, reason, comment_id, waived_at FROM qa_waivers"
        " WHERE repo = ? AND ticket_id = ? AND head = ?",
        (repo, ticket_id, head),
    ).fetchone()


def _prior(connection: sqlite3.Connection, where: str, args: tuple) -> Prior | None:
    row = connection.execute(
        f"""
        SELECT run_id, head, result FROM qa_runs
        WHERE arm = 'primary' AND state = 'reported' AND {where}
        ORDER BY finished_at DESC, rowid DESC LIMIT 1
        """,
        args,
    ).fetchone()
    return None if row is None else Prior(row["run_id"], row["head"], row["result"])


@dataclass(frozen=True)
class _ParsedTableRow:
    cells: tuple[str, ...]
    result_col: int | None = None


def _split_pipe_row(line: str) -> tuple[str, ...]:
    stripped = line.strip()
    inner = stripped[1:] if stripped.startswith("|") else stripped
    if inner.endswith("|") and not inner.endswith(r"\|"):
        inner = inner[:-1]
    return tuple(part.replace(r"\|", "|").strip() for part in _PIPE_CELL_SPLIT.split(inner))


def _table_rows(tokens: Sequence[Token]) -> list[_ParsedTableRow]:
    rows: list[_ParsedTableRow] = []
    quoted = 0
    in_thead = False
    in_tbody = False
    in_cell = False
    result_col: int | None = None
    cells: list[str] = []
    cell_parts: list[str] = []
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            quoted += 1
            continue
        if token.type == "blockquote_close":
            quoted -= 1
            continue
        if quoted:
            continue
        if token.type == "table_open":
            in_thead = False
            in_tbody = False
            result_col = None
        elif token.type == "table_close":
            in_thead = False
            in_tbody = False
            result_col = None
        elif token.type == "thead_open":
            in_thead = True
        elif token.type == "thead_close":
            in_thead = False
        elif token.type == "tbody_open":
            in_tbody = True
        elif token.type == "tbody_close":
            in_tbody = False
        elif token.type == "tr_open" and (in_thead or in_tbody):
            cells = []
        elif token.type in ("th_open", "td_open") and (in_thead or in_tbody):
            in_cell = True
            cell_parts = []
        elif token.type == "inline" and in_cell:
            cell_parts.append(token.content)
        elif token.type in ("th_close", "td_close") and in_cell:
            cells.append(" ".join(cell_parts).strip())
            in_cell = False
        elif token.type == "tr_close" and in_thead:
            if any(_QA_SCENARIO_ID.fullmatch(cell) or cell in _RESULT_WORDS for cell in cells):
                rows.append(_ParsedTableRow(tuple(cells), None))
            else:
                result_cols = [idx for idx, cell in enumerate(cells) if cell.casefold() == "result"]
                result_col = result_cols[0] if len(result_cols) == 1 else None
        elif token.type == "tr_close" and in_tbody:
            rows.append(_ParsedTableRow(tuple(cells), result_col))
        elif token.type == "inline" and index > 0 and tokens[index - 1].type == "paragraph_open":
            for line in token.content.splitlines():
                stripped = line.strip()
                if stripped.startswith("|") or _HEADERLESS_QA_ROW.match(stripped):
                    rows.append(_ParsedTableRow(_split_pipe_row(stripped), None))
    return rows


def _row_result_word(row: _ParsedTableRow) -> tuple[str | None, bool]:
    if len(row.cells) < 2:
        return None, False
    if row.result_col is not None:
        if row.result_col >= len(row.cells):
            return None, False
        cell = row.cells[row.result_col]
        word = cell if cell in _RESULT_WORDS else None
        other_words = [
            other
            for idx, other in enumerate(row.cells)
            if idx != 0 and idx != row.result_col and other in _RESULT_WORDS
        ]
        if other_words and (word is None or any(other != word for other in other_words)):
            return word, True
        return word, False
    matches = [cell for cell in row.cells[1:] if cell in _RESULT_WORDS]
    if not matches:
        return None, False
    if len(set(matches)) > 1:
        return None, True
    return matches[0], False


def _validated_scenario_rows(tokens: Sequence[Token]) -> list[tuple[str, str]] | None:
    raw_rows = _table_rows(tokens)
    if not raw_rows:
        return None
    validated: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in raw_rows:
        if len(row.cells) < 2:
            return None
        qa_id = row.cells[0]
        if not _QA_SCENARIO_ID.fullmatch(qa_id) or qa_id in seen:
            return None
        word, ambiguous = _row_result_word(row)
        if ambiguous or word is None:
            return None
        if word != "Failed" and word not in _NON_FAILURE_RESULT_WORDS:
            return None
        seen.add(qa_id)
        validated.append((qa_id, word))
    return validated


def _inline_visible_text(token: Token) -> str:
    if token.children is None:
        return token.content
    parts: list[str] = []
    for child in token.children:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif child.type == "image":
            parts.append(_inline_visible_text(child))
        elif child.type == "html_inline" and _HTML_BREAK.fullmatch(child.content.strip()):
            parts.append("\n")
    return "".join(parts)


def _extract_tagged_claims(tokens: Sequence[Token]) -> list[tuple[str, str]]:
    claims: list[tuple[str, str]] = []
    quoted = 0
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            quoted += 1
        elif token.type == "blockquote_close":
            quoted -= 1
        elif (
            not quoted
            and token.type == "inline"
            and index > 0
            and tokens[index - 1].type in ("paragraph_open", "heading_open")
        ):
            current: tuple[str, list[str]] | None = None
            for line in _inline_visible_text(token).splitlines():
                stripped = line.strip()
                match = _TAGGED_CLAIM.match(line)
                if match is not None:
                    if current is not None:
                        claims.append((current[0], " ".join(current[1])))
                    current = (match.group(1).lower(), [match.group(2)])
                    continue
                if current is not None:
                    if (
                        not stripped
                        or stripped.startswith("|")
                        or _HEADERLESS_QA_ROW.match(stripped)
                        or _EVIDENCE.match(line)
                    ):
                        claims.append((current[0], " ".join(current[1])))
                        current = None
                    else:
                        current[1].append(stripped)
            if current is not None:
                claims.append((current[0], " ".join(current[1])))
    return claims


def _finding_claims_match(tokens: Sequence[Token], failed: set[str]) -> bool:
    claims = _extract_tagged_claims(tokens)
    if any(tag in ("drift", "unresolved") for tag, _ in claims):
        return False
    blocking = [rest for tag, rest in claims if tag == "blocking"]
    for rest in blocking:
        qa_refs = {ref.lower() for ref in _CLAIM_QA_REF.findall(rest)}
        named = _LEADING_CLAIM_QA.match(rest)
        if named is not None:
            qa_id = named.group(1).lower()
            if not _QA_SCENARIO_ID.fullmatch(qa_id) or qa_id not in failed or qa_refs != {qa_id}:
                return False
            continue
        legacy = _LEADING_LEGACY_FINDING.match(rest)
        if (
            legacy is not None
            and len(blocking) == 1
            and len(failed) == 1
            and not qa_refs
            and _EXTRA_LEGACY_REF.search(rest[legacy.end() :]) is None
        ):
            continue
        return False
    return True


def _scenario_rows(body: str) -> list[tuple[str, str | None]]:
    rows: list[tuple[str, str | None]] = []
    for row in _table_rows(MARKDOWN.parse(body)):
        if len(row.cells) < 2 or not _QA_SCENARIO_ID.fullmatch(row.cells[0]):
            continue
        word, _ambiguous = _row_result_word(row)
        rows.append((row.cells[0], word))
    return rows


def _tagged(body: str, tag: str) -> tuple[str, ...]:
    return tuple(
        match.group(1)
        for line in body.splitlines()
        if (match := _TAGGED.match(line)) and match.group(2) == tag
    )


def _qa_run_id(body: str) -> str | None:
    found = _QA_RUN.findall(body)
    return found[-1] if found else None


def _reported_run(
    connection: sqlite3.Connection, key: tuple[str, str], fields: Mapping[str, str], comment_id: str,
    run_id: str | None,
) -> sqlite3.Row | None:
    where = "repo = ? AND ticket_id = ? AND head = ? AND runner = ? AND arm = ? AND scope != 'none'"
    args: list[object] = [*key, fields["head"], fields["runner"], fields["arm"]]
    if run_id is not None:
        where, args = f"{where} AND run_id = ?", [*args, run_id]
    if "attempt" in fields:
        where, args = f"{where} AND attempt = ?", [*args, int(fields["attempt"])]
    rows = connection.execute(
        f"""
        SELECT qa_runs.rowid, run_id, job_id, repo, ticket_id, head, runner, arm, qa_runs.state, comment_id,
               (SELECT handoff_comment_id FROM jobs WHERE jobs.id = qa_runs.job_id) AS handoff,
               (SELECT state FROM jobs WHERE jobs.id = qa_runs.job_id) AS job_state
        FROM qa_runs WHERE {where}
        ORDER BY qa_runs.state IN ('queued', 'running') DESC, qa_runs.rowid DESC
        """,
        args,
    ).fetchall()
    if run_id is None and "attempt" in fields and len(rows) > 1:
        return next((row for row in rows if row["handoff"] == comment_id), None)
    if run_id is None and any(row["comment_id"] is not None for row in rows):
        rows = [row for row in rows if row["handoff"] == comment_id or row["comment_id"] is not None]
    return rows[0] if rows else None


def _mixed_gemini_run(connection: sqlite3.Connection, row: sqlite3.Row) -> bool:
    found = connection.execute("SELECT detail FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
    if found is None:
        return False
    detail = json.loads(job_detail.load_row(connection, row["job_id"], found["detail"]) or "{}")
    return isinstance(detail, dict) and _mixed_runner(detail.get("assignment")) == _GEMINI_LANE


def _report_outcome(
    connection: sqlite3.Connection, row: sqlite3.Row | None, current: bool
) -> tuple[str, str | None]:
    if row is None:
        return ("qa-unmatched" if current else "qa-stale"), None
    if row["state"] == "reported" or row["comment_id"] is not None:
        return "qa-duplicate", None
    if not current:
        return "qa-stale", None if row["state"] == "stale" else "stale"
    if row["state"] not in OPEN_STATES or row["job_state"] == "cancelled":
        return "qa-stale", None
    if _superseded(connection, row):
        return "qa-stale", "stale"
    return "qa-reported", "reported"


def _superseded(connection: sqlite3.Connection, row: sqlite3.Row) -> bool:
    where, args = "arm = 'primary'", ()
    if row["arm"] != "primary":
        where, args = "arm = ? AND runner = ?", (row["arm"], row["runner"])
    return (
        connection.execute(
            f"""
            SELECT 1 FROM qa_runs
            WHERE repo = ? AND ticket_id = ? AND head = ? AND scope != 'none' AND rowid > ? AND {where}
            """,
            (row["repo"], row["ticket_id"], row["head"], row["rowid"], *args),
        ).fetchone()
        is not None
    )


def _resumed_by(connection: sqlite3.Connection, repo: str, ticket_id: str, head: str) -> str | None:
    found = connection.execute(
        """
        SELECT jobs.source_comment_id FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id
        WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.head = ?
          AND qa_runs.arm = 'primary'
          AND qa_runs.rowid > (
              SELECT MAX(rowid) FROM qa_runs
              WHERE repo = ? AND ticket_id = ? AND head = ? AND arm = 'primary'
                AND reason = 'resumed-qa'
          )
        ORDER BY qa_runs.rowid LIMIT 1
        """,
        (repo.lower(), ticket_id, head) * 2,
    ).fetchone()
    return None if found is None else found["source_comment_id"]


def _env_failure(row: sqlite3.Row) -> bool:
    if row["reason"] == "resumed-qa":
        return False
    return (row["result"] == "BLOCKED" and row["state"] != "stale") or (
        row["state"] == "cancelled" and row["reason"] in ("job-failed", "job-cancelled")
    )


def _report_attribution(
    body: str, result: str | None, reason: str | None, drift: bool,
) -> tuple[QaDiagnosisAttribution, str]:
    setup = QaDiagnosisAttribution("setup-failure", "lane-operator", True)
    if reason in ("job-failed", "job-cancelled"):
        return setup, f"absent evidence: {reason}"
    if result == "FAIL" or drift:
        tag = "drift" if drift else "blocking"
        finding = next(iter(_tagged(body, tag)), f"absent evidence: no {tag} finding")
        attribution = QaDiagnosisAttribution("drift", "qa", False) if drift else (
            QaDiagnosisAttribution("product-defect", "builder", False)
        )
        return attribution, finding
    gaps = body.partition("Gaps:")[2].split("\n\n")[0] or body
    lines = [
        line.strip("- ") for line in gaps.splitlines()
        if line.strip() and not line.startswith(("<!--", "#", "|", "Evidence:"))
    ]
    for pattern, attribution in (
        (r"doctor|reported BLOCKED|launch-failed|\bboot\b", setup),
        (r"artifact-(missing|mismatch)|lane-(commit|method)|evidence-malformed|dropped-twice|handover-",
         QaDiagnosisAttribution("invalid-evidence", "qa", True)),
        (r"\b(pack|fixture)\b", QaDiagnosisAttribution("fixture-unavailable", "fixture-owner", True)),
    ):
        for line in lines:
            if re.search(pattern, line, re.I):
                return attribution, line
    return QaDiagnosisAttribution("unknown", "qa", True), f"absent evidence: {next(iter(lines), 'no QA observation')}"


def _next_check(
    cause: QaDiagnosisCause, ticket: TrackedTicket, target: str, head: str, source: QaDiagnosisSource,
) -> str:
    at = f"{target} at {head[:12]}"
    base = ticket.factory.base_branch
    lane = f"lane {source.lane}" if source.lane else "the QA lane"
    match cause:
        case "product-defect":
            return f"Reproduce {at} and compare the failing step with {base} before fixing it."
        case "pre-existing":
            return f"Confirm {target} fails the same way on {base} and track the existing defect."
        case "setup-failure":
            return f"Check boot logs and rerun the doctor for {lane} before retrying {at}."
        case "fixture-unavailable":
            return f"Restore the required fixture pack for {lane} and rerun {at}."
        case "invalid-evidence":
            return f"Compare the bundle from {lane} with its manifest and recollect evidence for {at}."
        case "drift":
            verify = ticket.factory.qa.verify if ticket.factory.qa else None
            return f"Run maintain-verification-skill on {verify or 'the verify skill'} for {target} on {base}."
        case "unknown":
            return f"Record comparable observations for {at} and on {base} with the same fixture."


@dataclass(frozen=True)
class _LaneScenario:
    row: sqlite3.Row
    scenario: str
    entry: dict
    evidence: qa_audit.LaneEvidence
    gaps: tuple[qa_audit.Gap, ...]


def _lane_priority(target: _LaneScenario, drift: bool) -> int:
    if target.row["kind"] == "head":
        if drift and target.entry.get("cause") == "drift":
            return 0
        if target.entry.get("result") == "failed" and target.entry.get("cause") == "product":
            return 1
        if target.entry.get("result") == "inconclusive":
            return 2
    if target.row["state"] != "reported" or target.evidence.result.get("status") == "BLOCKED" or target.gaps:
        return 3
    return 4


def _observed_result(entry: dict) -> str:
    observed = entry.get("observed")
    findings = entry.get("findings")
    if isinstance(observed, str) and observed.strip():
        return observed
    if isinstance(findings, list) and findings and isinstance(findings[0], dict):
        observed = findings[0].get("observed")
    return observed if isinstance(observed, str) else ""


def _lane_attribution(
    target: _LaneScenario,
    candidates: list[_LaneScenario],
    pack: str | None,
    detail: dict,
    drift: bool,
    body: str,
) -> tuple[QaDiagnosisAttribution, str]:
    from lib.qa_attribution import attribute_failure

    if drift and target.entry.get("cause") == "drift":
        observed = _observed_result(target.entry) or next(iter(_tagged(body, "drift")), "absent evidence: no observation")
        return QaDiagnosisAttribution("drift", "qa", False), observed
    base_commit = detail.get("base_commit") or target.row["base_commit"]
    base = next((
        item for item in candidates
        if item.scenario == target.scenario and item.row["kind"] in ("base-check", "regression")
        and item.row["commit_sha"] == base_commit and item is not target
    ), None)
    current = _lane_checks(target, pack)
    previous = _lane_checks(base, pack) if base else None
    result = attribute_failure(current, previous, new_journey=target.scenario in detail.get("new", []))
    observed = result.observation
    if result.cause == "unknown" and (
        observed.startswith(("head missing ", "base missing "))
        or observed.endswith((" | no base observation", " | new journey without a baseline"))
    ):
        observed = f"absent evidence: {target.row['reason'] or observed}"
    return QaDiagnosisAttribution(result.cause, result.role, result.inconclusive), observed


def _lane_checks(target: _LaneScenario, pack: str | None) -> LaneChecks:
    from lib.qa_attribution import Check, LaneChecks, ScenarioResult

    row = target.row
    status = target.evidence.result.get("status")
    reason = row["reason"] or ""
    lane = f"lane {row['lane_no']} ({row['kind']})"
    boot = fixture = artifact = app = None
    if reason.startswith("launch-failed"):
        boot = Check(False, f"{lane} {row['state']}: {reason}")
    elif status in ("BLOCKED", "PASS", "ISSUES"):
        doctor = target.evidence.result.get("doctor")
        message = doctor if isinstance(doctor, str) and doctor.strip() else f"{lane} reported {status}"
        boot = Check(status != "BLOCKED", message)
        if boot.ok:
            missing = pack and pack != "none" and pack_key(pack) not in json.loads(row["pack_keys"] or "[]")
            fixture = Check(not missing, f"{lane} missing pack {pack}" if missing else f"{lane} fixture ready")
    if reason.startswith(("dropped-twice", "handover-timeout", "handover-ended")):
        artifact = Check(False, f"{lane} {reason}")
    elif target.evidence.manifest and not target.gaps:
        artifact = Check(True, f"{lane} manifest")
    entry = target.entry
    if entry:
        app = ScenarioResult(entry["id"], entry["result"], _observed_result(entry), entry.get("cause"))
        mismatches = target.evidence.manifest.get("mismatches")
        if app.result == "failed" and isinstance(mismatches, list):
            for mismatch in mismatches:
                path = mismatch.get("path") if isinstance(mismatch, dict) else None
                if isinstance(path, str) and qa_audit.canonical_path(path).startswith(f"{app.id}/"):
                    artifact = Check(False, f"{lane} artifact-mismatch {path}")
                    break
    return LaneChecks(boot, fixture, app, artifact, target.gaps)


def _lane_scenarios(
    rows: list[sqlite3.Row], detail: dict, folder: str | None, run_head: str,
) -> list[_LaneScenario]:
    from lib.brief.qa import AFTER_SCREENSHOT

    evidence = []
    for row in rows:
        number = row["lane_no"]
        result = (job_detail.as_object(row["result"]) or {}) if row["state"] == "reported" else {}
        manifest = {}
        if result and folder:
            try:
                manifest = job_detail.as_object((Path(folder) / f"lane-{number}" / MANIFEST_NAME).read_text()) or {}
            except (OSError, ValueError):
                pass
        evidence.append(qa_audit.LaneEvidence(number, row["commit_sha"], result.get("method", ""), result, manifest))
    asked = [
        qa_audit.AskedScenario(sid, f"{sid}/{AFTER_SCREENSHOT}", f"{sid}/{PASS_OUTPUT}")
        for sid in (item.replace("qa-", "s-", 1) for item in detail.get("scenarios", []))
    ]
    audit = qa_audit.audit(
        [lane for lane in evidence if lane.result], asked, start_commit=run_head, current_head=run_head
    )
    gaps = () if audit == "clean" else audit
    scenarios = []
    for row, lane in zip(rows, evidence, strict=True):
        entries = {item["id"]: item for item in lane.result.get("scenarios", [])}
        for scenario in json.loads(row["scenarios"]):
            sid = scenario.replace("qa-", "s-", 1)
            relevant = tuple(gap for gap in gaps if gap.lane in (None, lane.lane) and gap.scenario in (None, sid))
            scenarios.append(_LaneScenario(row, scenario, entries.get(sid, {}), lane, relevant))
    return scenarios
