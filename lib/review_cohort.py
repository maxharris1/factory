from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from lib import epoch, eval_corpus, eval_report, eval_review_inputs, eval_route_trace, types
from lib.eval_review_inputs import Challenger, Exclusion, FrozenCase, ReviewCandidate, ReviewEvent, ReviewSample
from lib.experiment_replay import WorkItem
from lib.experiment_spec import AssignmentSubject, ExperimentSpec, allocation_key_for
from lib.redact import redact

_REDACTED = re.compile(r"\[redacted[\w-]*\]")
_INDEX_LINE = re.compile(r"^index [0-9a-f]{40}\.\.[0-9a-f]{40}(?: [0-7]{6})?$", re.MULTILINE)
CATEGORIES: dict[str, tuple[str, ...]] = {
    "missing-history": (
        "missing-history", "missing-review", "missing-requirements", "missing-diff", "missing-evidence",
        "input-after-as-of",
    ),
    "ambiguous-revision": ("ambiguous-revision", "ambiguous-diff", "conflicting-retry", "work-id-mismatch"),
    "ambiguous-exposure": ("ambiguous-exposure",),
    "opt-out": ("not_opted_in",),
    "sensitive-input": ("sensitive-input", "contaminated-input"),
    "calibration-overlap": ("calibration",),
    "sibling-allocation": ("sibling-allocation",),
    "not-sampled": ("not_sampled",),
}


@dataclass(frozen=True)
class _FirstReview:
    subject: AssignmentSubject
    boundary: datetime
    head: str | None
    builder_model: str | None


def _first_round(value: object) -> bool:
    return str(value).partition("/")[0] == "1"


def _first_reviews(
    db: sqlite3.Connection, project: str, window: eval_report.MetricWindow,
) -> dict[str, _FirstReview]:
    epoch.register(db)
    db.row_factory = sqlite3.Row
    within, bounds = window.sql("f.boundary")
    dated = {"job_id", "recorded_at"} <= eval_report._columns(db, "job_exposure")
    exposure = "LEFT JOIN job_exposure e ON e.job_id = j.id AND j.action != 'review'" if dated else ""
    rows = db.execute(f"""
        WITH first_review AS (
            SELECT ticket_id, min(epoch(created_at)) AS boundary FROM jobs
            WHERE lower(repo) = ? AND action = 'review' GROUP BY ticket_id
        )
        SELECT j.id, j.ticket_id, j.action, j.head, j.detail, f.boundary,
               {"epoch(e.recorded_at) <= f.boundary" if dated else "0"} AS exposed
        FROM jobs j JOIN first_review f USING (ticket_id) {exposure}
        WHERE lower(j.repo) = ? AND j.action IN ('build', 'fix', 'review')
          AND epoch(j.created_at) <= f.boundary AND {within}
        ORDER BY j.ticket_id, epoch(j.created_at), j.id
    """, (project, project, *bounds))
    groups = defaultdict(list)
    ids = []
    for row in rows:
        groups[str(row["ticket_id"])].append(row)
        if row["exposed"]:
            ids.append(row["id"])
    builders = eval_route_trace._jobs(db, ids)
    result = {}
    for ticket, group in groups.items():
        boundary = group[0]["boundary"]
        reviews = [row for row in group if row["action"] == "review"]
        details = [eval_route_trace._detail(row["detail"]) or {} for row in reviews]
        revisions = {(row["head"], detail.get("risk")) for row, detail in zip(reviews, details)}
        head, risk = revisions.pop() if len(revisions) == 1 else (None, None)
        if not all(_first_round(detail.get("round", 1)) for detail in details):
            head = None
        attempts = [row for row in group if row["action"] != "review"]
        executions = [builders.get(row["id"], {}).get("executed") or {} for row in attempts]
        harnesses = {eval_route_trace._harness(e.get("harness")) for e in executions}
        harness = harnesses.pop() if len(harnesses) == 1 else None
        build = next((builders.get(row["id"]) for row in reversed(attempts) if row["action"] == "build"), None)
        detail = build["detail"] if build else None
        subject = AssignmentSubject(
            project, ticket, risk=risk, ticket_type=(detail or {}).get("ticket_type"),
            role="builder", harness=harness,
        )
        model = eval_route_trace._model(executions[-1].get("model")) if executions else None
        result[f"{project}#{ticket}"] = _FirstReview(
            subject, datetime.fromtimestamp(boundary, timezone.utc), head, model,
        )
    return result


def _diff(checkout: Path, base: str, head: str) -> str | None:
    git = ["git", "--no-replace-objects", "-c", "protocol.allow=never", "-C", str(checkout)]
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    try:
        kinds = subprocess.run(
            [*git, "cat-file", "--batch-check=%(objecttype)"], input=f"{base}\n{head}\n".encode(),
            capture_output=True, env=env, check=True,
        )
        if kinds.stdout.splitlines() != [b"commit", b"commit"]:
            return None
        result = subprocess.run(
            [*git, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--full-index", base, head],
            capture_output=True, env=env, check=True,
        )
        return result.stdout.decode()
    except (subprocess.CalledProcessError, UnicodeDecodeError):
        return None


def _project_record(record: dict, review: _FirstReview) -> ReviewCandidate | str:
    if not review.head:
        return "ambiguous-revision"
    if review.subject.harness in (None, "unknown"):
        return "ambiguous-exposure"
    if review.subject.ticket_type != "feature":
        return "type-not-eligible"
    subject = replace(
        review.subject, opted_in=record.get("opted_in") is True,
        initiative_id=record.get("initiative_id"), parent_id=record.get("parent_id"),
    )
    if not subject.opted_in:
        return "not_opted_in"
    if record.get("private") is not False:
        return "sensitive-input"
    raw = record.get("requirements")
    if not isinstance(raw, dict) or not isinstance(raw.get("ticket"), str) or not isinstance(raw.get("criteria"), list):
        return "missing-requirements"
    if not isinstance(raw.get("recorded_at"), str) or not all(isinstance(c, str) for c in raw["criteria"]):
        return "missing-requirements"
    work = WorkItem(raw.get("id", record["work"]), raw["recorded_at"], raw["ticket"], tuple(raw["criteria"]))
    events = []
    for event in record.get("events", []):
        kind = event.get("kind")
        if kind not in ("ready", "review-start", "proof", "check"):
            continue
        if not _first_round(event.get("round_number", event.get("round", 1))):
            continue
        try:
            at = eval_review_inputs._at(event.get("recorded_at"))
        except eval_review_inputs._Ineligible as error:
            return str(error)
        if at > review.boundary:
            continue
        head = event.get("head")
        if kind == "review-start":
            if head != review.head:
                return "ambiguous-revision"
            at = review.boundary
        text = event.get("text", "") if kind in ("proof", "check") and head == review.head else ""
        base, actor = event.get("base", ""), event.get("actor", "")
        if not all(isinstance(value, str) for value in (head, base, text, actor)):
            return "missing-history"
        events.append(ReviewEvent(kind, at.isoformat(), head, base, text, actor, bool(event.get("contaminated"))))
    return ReviewCandidate(subject, work, tuple(events), review.builder_model)


def _evidence(events: Iterable[ReviewEvent], base: str, head: str) -> list[ReviewEvent]:
    return [e for e in events if e.kind in ("proof", "check") and eval_review_inputs._reviewed(e, base, head)]


def _recorded_candidate(records: set[ReviewCandidate | str], checkout: Path) -> ReviewCandidate | str:
    if not records:
        return "missing-history"
    versions: set[tuple | str] = set()
    events: set[ReviewEvent] = set()
    for candidate in records:
        if isinstance(candidate, str):
            versions.add(candidate)
            continue
        events.update(candidate.events)
        blinded = frozenset(replace(e, actor="") for e in candidate.events if e.kind != "ready")
        versions.add((candidate.subject, candidate.requirements, candidate.builder_model, blinded))
    if len(versions) != 1:
        return "ambiguous-revision"
    version = versions.pop()
    if isinstance(version, str):
        return version
    subject, work, model, _ = version

    try:
        at, base, head = eval_review_inputs._boundary(tuple(events))
    except eval_review_inputs._Ineligible as error:
        return str(error)
    patch = _diff(checkout, base, head)
    if patch is None:
        return "missing-history"
    evidence = (e.text for e in _evidence(events, base, head))
    texts = (work.ticket, *work.criteria, _INDEX_LINE.sub("", patch), *evidence)
    if any(len(_REDACTED.findall(redact(text))) > len(_REDACTED.findall(text)) for text in texts):
        return "sensitive-input"
    diff = ReviewEvent("diff", at.isoformat(), head, base, patch)
    return ReviewCandidate(subject, work, (*events, diff), model)


def _resolve(
    project: str, db: Path, history: Path, checkout: Path, since: str | None, until: str | None,
) -> dict[str, ReviewCandidate | str]:
    if eval_corpus._head_slug(checkout) != project:
        raise ValueError("checkout does not match project")
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        reviews = _first_reviews(connection, project, eval_report.metric_window(since, until))
    records: dict[str, set[ReviewCandidate | str]] = defaultdict(set)
    with history.open(encoding="utf-8") as lines:
        for line in lines:
            if line.strip():
                record = json.loads(line)
                work = record["work"]
                if work in reviews:
                    records[work].add(_project_record(record, reviews[work]))
    return {work: _recorded_candidate(records[work], checkout) for work in reviews}


def _case_id(spec: ExperimentSpec, work: str) -> str:
    return hashlib.sha256(f"{spec.experiment_id}\x1f{spec.sample_rule.salt}\x1f{work}".encode()).hexdigest()


def _freeze(
    spec: ExperimentSpec, resolved: Mapping[str, ReviewCandidate | str], challengers: Mapping[str, Challenger],
) -> ReviewSample:
    candidates = [c for c in resolved.values() if isinstance(c, ReviewCandidate)]
    excluded = [Exclusion(_case_id(spec, work), c) for work, c in resolved.items() if isinstance(c, str)]
    sample = eval_review_inputs.freeze_review_inputs(spec, candidates, challengers=challengers)
    return ReviewSample(sample.cases, tuple(sorted([*excluded, *sample.excluded], key=lambda row: row.case_id)))


def freeze_review_cohort(
    spec: ExperimentSpec, *, project: str, db: Path, history: Path, checkout: Path,
    challengers: Mapping[str, Challenger], since: str | None = None, until: str | None = None,
) -> ReviewSample:
    project = types.repo_slug(project).lower()
    return _freeze(spec, _resolve(project, db, history, checkout, since, until), challengers)


@dataclass(frozen=True)
class EvidencePin:
    kind: str
    recorded_at: str
    sha256: str


@dataclass(frozen=True)
class CasePin:
    case_id: str
    work: str
    allocation_key: str
    boundary: str
    requirements_id: str
    requirements_recorded_at: str
    requirements_sha256: str
    base: str
    head: str
    diff_sha256: str
    evidence: tuple[EvidencePin, ...]


@dataclass(frozen=True)
class PilotCohort:
    candidates: int
    sample: ReviewSample
    pins: tuple[CasePin, ...]
    work_by_case: dict[str, str]
    history_sha256: str

    def by_reason(self) -> dict[str, int]:
        return dict(sorted(Counter(row.reason for row in self.sample.excluded).items()))

    def by_category(self) -> dict[str, int]:
        counts = dict.fromkeys([*CATEGORIES, "not-eligible"], 0)
        for reason, count in self.by_reason().items():
            category = next((name for name, reasons in CATEGORIES.items() if reason in reasons), "not-eligible")
            counts[category] += count
        return counts

    def private_cases(self) -> Iterable[dict]:
        for case, pin in zip(self.sample.cases, self.pins, strict=True):
            yield {
                **asdict(pin),
                "as_of": case.as_of,
                "input_sha256": case.input_sha256,
                "payload": next((c.payload for c in case.challengers if c.payload is not None), None),
                "challengers": {
                    c.harness: {"status": c.status, "input_sha256": case.input_sha256 if c.payload else None}
                    for c in case.challengers
                },
            }

    def private_exclusions(self) -> Iterable[dict]:
        for row in self.sample.excluded:
            yield {"work": self.work_by_case[row.case_id], **asdict(row)}

    def summary(self) -> dict:
        cases = [
            {
                "case_id": case.case_id,
                "input_sha256": case.input_sha256,
                "challengers": {c.harness: c.status for c in case.challengers},
            }
            for case in self.sample.cases
        ]
        exclusions = [asdict(row) for row in self.sample.excluded]
        return {
            "format": "review-cohort/1",
            "history_sha256": self.history_sha256,
            "cohort_sha256": _json_digest({"cases": cases, "exclusions": exclusions}),
            "candidates": self.candidates,
            "eligible": len(cases),
            "excluded": len(exclusions),
            "by_category": self.by_category(),
            "by_reason": self.by_reason(),
            "cases": cases,
        }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _json_digest(value: object) -> str:
    return _sha256(json.dumps(value, sort_keys=True, separators=(",", ":")))


def _utc(at: str) -> str:
    return at.replace("+00:00", "Z")


def _pin(case: FrozenCase, work: str, key: str, candidate: ReviewCandidate) -> CasePin:
    requirements = candidate.requirements
    assert requirements is not None
    diff = next(e for e in candidate.events if e.kind == "diff")
    evidence = {
        EvidencePin(e.kind, _utc(e.recorded_at), _sha256(e.text))
        for e in _evidence(candidate.events, diff.base, diff.head)
    }
    return CasePin(
        case.case_id, work, key, case.as_of, requirements.id, _utc(requirements.recorded_at),
        _json_digest({"ticket": requirements.ticket, "criteria": requirements.criteria}),
        diff.base, diff.head, _sha256(diff.text),
        tuple(sorted(evidence, key=lambda pin: (pin.recorded_at, pin.kind, pin.sha256))),
    )


def _units(spec: ExperimentSpec, subject: AssignmentSubject) -> set[str]:
    return {allocation_key_for(spec.allocation_unit, subject), allocation_key_for("initiative", subject)}


def _work_id(subject: AssignmentSubject) -> str:
    return f"{subject.repo.strip().lower()}#{subject.ticket_id.strip()}"


def _history_metadata(history: Path, calibration: Sequence[AssignmentSubject]) -> tuple[list[AssignmentSubject], str]:
    controls = {_work_id(s): s for s in calibration}
    subjects = list(calibration)
    digests = set()
    with history.open(encoding="utf-8") as lines:
        for line in lines:
            if line.strip():
                record = json.loads(line)
                if isinstance(record.get("events"), list):
                    record["events"] = sorted({_json_digest(event) for event in record["events"]})
                digests.add(_json_digest(record))
                control = controls.get(str(record["work"]).lower())
                if control is not None:
                    subjects.append(replace(
                        control, initiative_id=record.get("initiative_id"), parent_id=record.get("parent_id"),
                    ))
    return subjects, _json_digest(sorted(digests))


def select_pilot_cohort(
    spec: ExperimentSpec, *, project: str, db: Path, history: Path, checkout: Path,
    challengers: Mapping[str, Challenger], calibration: Sequence[AssignmentSubject] = (),
    since: str | None = None, until: str | None = None,
) -> PilotCohort:
    """Select the paired pilot cases: one per allocation unit and initiative, the lowest case id.

    Calibration subjects block their own work and every work sharing their
    allocation unit or initiative, as given or as their history records them.
    Every ticket with a first review in the window is a candidate, so cases and
    exclusions together account for all of them.
    """
    project = types.repo_slug(project).lower()
    resolved = _resolve(project, db, history, checkout, since, until)
    controls = {_work_id(s) for s in calibration}
    subjects, history_sha256 = _history_metadata(history, calibration)
    blocked = set().union(*(_units(spec, s) for s in subjects))
    selectable: dict[str, tuple[str, str, set[str], ReviewCandidate]] = {}
    for work, candidate in resolved.items():
        if isinstance(candidate, ReviewCandidate):
            units = _units(spec, candidate.subject)
            if work in controls or units & blocked:
                resolved[work] = "calibration"
            else:
                key = allocation_key_for(spec.allocation_unit, candidate.subject)
                selectable[_case_id(spec, work)] = (work, key, units, candidate)
    sample = _freeze(spec, resolved, challengers)

    cases, pins, excluded, taken = [], [], list(sample.excluded), set()
    for case in sample.cases:
        work, key, units, candidate = selectable[case.case_id]
        if units & taken:
            excluded.append(Exclusion(case.case_id, "sibling-allocation"))
            continue
        taken |= units
        cases.append(case)
        pins.append(_pin(case, work, key, candidate))
    return PilotCohort(
        len(resolved),
        ReviewSample(tuple(cases), tuple(sorted(excluded, key=lambda row: row.case_id))),
        tuple(pins),
        {_case_id(spec, work): work for work in resolved},
        history_sha256,
    )
