from __future__ import annotations

import argparse
import base64
import errno
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal, TypeVar

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import intent_snapshot, journey_assessment, journey_case, journey_challenge, journey_run
from lib.eval_parent_cohort import UNIT_ID
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.scenarios import Scenario
from lib.intent_snapshot import IntentSnapshot
from lib.journey_case import JourneyCase, Subject
from lib.project_identity import (
    ProjectIdentityError,
    ProjectIdentityRegistry,
    RepoBinding,
    normalize_repo,
    project_id,
)
from lib.qa_charter import Budget, Intent
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES
from lib.qa_trial_readiness import _GROUPED_SHA1, _GROUPED_SHA256
from scripts import journey_browser_control as browser
from scripts import parent_verification_report as report
from scripts import verify_dashboard
from scripts.parent_verification_report import Refused

ROOT = Path(__file__).resolve().parents[1]
VERIFIER_ID = "journey-verify"
PROTOCOL_VERSION = "journey-verify/1"
LEDGER_VERSION = 1
CONTROL_PROJECT = "journey-control"
CONTROL_REPO = "factory-control/journey-browser"
CONTROL_ADAPTER_NAME = "browser-control"
CONTROL_EXPORTED_AT = "2026-12-19T00:00:00Z"
CONTROL_BASE = "a" * 40
CONTROL_HEADS = MappingProxyType({"clean": "b" * 40, "clipped": "c" * 40, "restored": "d" * 40})
CONTROL_REVISIONS = MappingProxyType({
    CONTROL_BASE: "clean",
    CONTROL_HEADS["clean"]: "clean",
    CONTROL_HEADS["clipped"]: "clipped",
    CONTROL_HEADS["restored"]: "repaired",
})
EntryStatus = Literal["eligible", "held", "duplicate"]
HoldReason = Literal["pending-implementation", "no-scenarios", "duplicate-event"]
T = TypeVar("T")
_RAW_HEX = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_ARTIFACT_KEY = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_LEDGER_STARTED_FIELDS = frozenset(
    {"version", "event", "project", "event_id", "attempt", "protocol", "base", "head"}
)
_LEDGER_FINISHED_FIELDS = frozenset({
    "version",
    "event",
    "project",
    "event_id",
    "attempt",
    "completed",
    "complete",
    "verdict",
    "scope",
    "rehearsal",
    "attribution",
    "unavailable",
    "incomplete_reasons",
    "artifacts_verified",
})


@dataclass(frozen=True)
class Candidate:
    parent: str
    journey: str
    project: str
    repo: str
    intent_revision: str
    implementation: Literal["approved", "integrated", "pending"]
    scenarios: int
    required_qa: str
    base: str | None = None
    head: str | None = None
    builder: str | None = None
    intent: IntentSnapshot | None = None
    case: JourneyCase | None = None
    challenge: journey_challenge.Plan | None = None
    created_at: str | None = None
    observed_at: str | None = None
    merged_at: str | None = None


@dataclass(frozen=True)
class Batch:
    project: str
    repo: str
    source_kind: str
    exported_at: str
    input_digest: str
    as_of: str
    as_of_excluded: int
    projects: ProjectIdentityRegistry
    candidates: tuple[Candidate, ...]


def _canonical(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _check_version(raw: dict, expected: int) -> None:
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != expected:
        raise Refused("version-mismatch")


def verify_intent_record(raw: dict, *, parent: str, intent_revision: str) -> IntentSnapshot:
    _check_version(raw, intent_snapshot.VERSION)
    try:
        snap = intent_snapshot.read_record(raw)
        criteria = tuple(Criterion(r.ac, r.outcome) for r in snap.requirements)
        if any(not isinstance(c.id, str) or not c.id.strip() for c in criteria):
            raise Refused("invalid-intent")
        if len({c.id for c in criteria}) != len(criteria):
            raise Refused("invalid-intent")
        evidence = CriteriaEvidence(
            snap.issue_key, snap.issue_url, snap.source, snap.source_url,
            text="",
            criteria=criteria,
            cut=None,
            qa_criteria=tuple(r.ac for r in snap.requirements if r.owner == "qa"),
        )
        rebuilt = intent_snapshot.freeze(
            evidence,
            exclusions=snap.exclusions,
            decisions=tuple(r.decision for r in snap.decisions),
            authorities={
                r.decision.author for r in snap.decisions if r.status != "missing-authority" and r.decision.author
            },
        )
        if _canonical(intent_snapshot.to_record(rebuilt)) != _canonical(raw):
            raise Refused("tampered-intent")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Refused("invalid-intent") from None
    if (snap.issue_key, snap.revision) != (parent, intent_revision):
        raise Refused("intent-binding")
    return snap


def verify_case_record(
    raw: dict, *, intent: IntentSnapshot, subject: Subject, project: str, projects: ProjectIdentityRegistry
) -> JourneyCase:
    _check_version(raw, journey_case.VERSION)
    try:
        case = journey_case.read_record(raw, intent=intent, subject=subject, projects=projects)
        if _canonical(journey_case.to_record(case)) != _canonical(raw):
            raise Refused("tampered-case")
        if project_id(case.project) != project_id(project):
            raise Refused("case-binding")
    except journey_case.CaseError as exc:
        if str(exc).startswith("journey case record changed"):
            raise Refused("tampered-case") from None
        if str(exc).startswith(("intent changed", "subject changed", "mixed project")):
            raise Refused("case-binding") from None
        raise Refused("invalid-case") from None
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Refused("invalid-case") from None
    return case


def verify_challenge_record(raw: dict, *, case: JourneyCase, intent: IntentSnapshot) -> journey_challenge.Plan:
    if not isinstance(raw, dict):
        raise Refused("invalid-challenge")
    try:
        body = {k: v for k, v in raw.items() if k != "digest"}
        if raw.get("digest") != hashlib.sha256(_canonical(body).encode()).hexdigest():
            raise Refused("tampered-challenge")

        promise = body["promise"]
        scenario = Scenario(promise["scenario"], promise["criterion"], "", promise["passes"], None, ())
        transition = journey_challenge.Transition(**body["transition"])
        writes, reset = body["writes"], body["reset"]["command"]
        arms, minutes = body["budget"]["arms"], body["budget"]["minutes"]
        if type(writes) is not bool or type(arms) is not int or type(minutes) is not int:
            raise Refused("invalid-challenge")
        if transition.adds is not None and type(transition.adds) is not int:
            raise Refused("invalid-challenge")
        fields = (
            scenario.id, scenario.criterion, scenario.passes, transition.id, transition.capability,
            transition.consequence, body["environment"], reset,
        )
        if not all(isinstance(value, str) for value in fields):
            raise Refused("invalid-challenge")
        request_intent = Intent(
            scenario,
            target="",
            consequences=frozenset({transition.consequence}),
            fixtures=frozenset(body["fixtures"]),
            environment=body["environment"],
            action="write" if writes else "read",
        )
        request = journey_challenge.Request(
            request_intent, (transition,), reset, 60 * (minutes + HANDOVER_MARGIN_MINUTES)
        )
        plan = journey_challenge.plan(request, Budget(arms))
    except (KeyError, TypeError, ValueError):
        raise Refused("invalid-challenge") from None
    if not isinstance(plan, journey_challenge.Plan) or json.loads(journey_challenge.serialize(plan)) != raw:
        raise Refused("catalog-forgery")
    if (case.parent, case.revision) != (intent.issue_key, intent.revision):
        raise Refused("challenge-binding")
    requirement = next((r for r in intent.requirements if r.id == case.requirement), None)
    if requirement is None or scenario.criterion != requirement.ac:
        raise Refused("challenge-binding")
    return plan


def _is_permitted_case_actor(path: tuple[str | int, ...], value: object) -> bool:
    return (
        len(path) == 4 and path[0] == "candidates" and type(path[1]) is int and path[2:] == ("case", "actor")
        and isinstance(value, dict) and value.keys() == {"text", "source"}
        and all(isinstance(item, str) for item in value.values())
    )


def _check_batch_input(raw: object) -> None:
    def unsafe(text: str) -> bool:
        return report._unsafe(report._INPUT_HASH.sub("hash0000", text))

    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = (*path, key)
                if "adapter" in key.casefold():
                    raise Refused("candidate-selected-adapter")
                if key.casefold() in report._FORBIDDEN and not _is_permitted_case_actor(child_path, child):
                    raise Refused("forbidden-field")
                if report._SECRET_FIELD.search(key) or unsafe(key):
                    raise Refused("unsafe-input")
                visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, (*path, index))
        elif isinstance(value, str) and unsafe(value):
            raise Refused("unsafe-input")

    visit(raw, ())


def _check_batch_project(raw: dict, expected: str, repo: str) -> None:
    report._check_project(raw, expected, repo)
    if any(key == "project" and value != expected for key, value in report._entries(raw)):
        raise Refused("project-mismatch")


_REQUIRED = {"parent", "journey", "project", "repo", "intent_revision", "implementation", "scenarios", "required_qa"}
_PAYLOAD = ("base", "head", "builder", "intent", "case", "challenge")
_TIMESTAMPS = ("created_at", "observed_at", "merged_at")
_CANDIDATE_FIELDS = {*_REQUIRED, *_PAYLOAD, *_TIMESTAMPS}


def _parse_candidate(raw: dict, projects: ProjectIdentityRegistry) -> Candidate:
    if not _REQUIRED <= raw.keys() <= _CANDIDATE_FIELDS:
        raise Refused("invalid-batch")
    for key in ("parent", "journey", "intent_revision"):
        if not isinstance(raw[key], str) or not UNIT_ID.fullmatch(raw[key]):
            raise Refused("invalid-batch")
    if raw["parent"] == raw["journey"] or raw["implementation"] not in ("approved", "integrated", "pending"):
        raise Refused("invalid-batch")
    if type(raw["scenarios"]) is not int or raw["scenarios"] < 0:
        raise Refused("invalid-batch")
    if raw["implementation"] != "pending" and raw["scenarios"] > 0:
        if any(raw.get(key) is None for key in _PAYLOAD):
            raise Refused("invalid-batch")
    for key in ("required_qa", "builder"):
        value = raw.get(key)
        if key == "builder" and value is None:
            continue
        if not isinstance(value, str) or not value or value != value.strip():
            raise Refused("invalid-batch")

    repo = normalize_repo(raw["repo"])
    base, head = raw.get("base"), raw.get("head")
    subject = None
    if base is not None or head is not None:
        if not isinstance(base, str) or not isinstance(head, str):
            raise Refused("invalid-batch")
        subject = journey_case._subject(Subject(repo, base, head))

    intent = case = challenge = None
    if raw.get("intent") is not None:
        intent = verify_intent_record(raw["intent"], parent=raw["parent"], intent_revision=raw["intent_revision"])
    if raw.get("case") is not None:
        if intent is None or subject is None:
            raise Refused("invalid-batch")
        case = verify_case_record(raw["case"], intent=intent, subject=subject, project=raw["project"], projects=projects)
    if raw.get("challenge") is not None:
        if case is None or intent is None:
            raise Refused("invalid-batch")
        challenge = verify_challenge_record(raw["challenge"], case=case, intent=intent)
    return Candidate(**dict(raw, repo=repo, intent=intent, case=case, challenge=challenge))


def apply_batch_as_of(batch: Batch, as_of: str) -> Batch:
    cutoff = report._check_timestamp(as_of)
    if cutoff > datetime.fromisoformat(batch.exported_at):
        raise Refused("as-of-after-export")
    if cutoff > datetime.fromisoformat(batch.as_of):
        raise Refused("as-of-after-cutoff")

    projected = []
    for index, candidate in enumerate(batch.candidates):
        row: dict[str, int | str] = {"index": index}
        for key in _TIMESTAMPS:
            if (stamp := getattr(candidate, key)) is not None:
                row[key] = stamp
        projected.append(row)
    filtered, excluded = report.apply_as_of(
        {"provenance": {"exported_at": batch.exported_at}, "candidates": projected}, as_of
    )
    kept = tuple(
        replace(batch.candidates[row["index"]], merged_at=row.get("merged_at")) for row in filtered["candidates"]
    )
    return replace(batch, candidates=kept, as_of=as_of, as_of_excluded=batch.as_of_excluded + excluded)


def load_batch(
    text: str, *, project: str | None = None, as_of: str | None = None, digest: str | None = None
) -> Batch:
    envelope = {"schema_version", "provenance", "candidates"}
    provenance = {"source_kind", "project_id", "repo", "exported_at"}
    try:
        raw = json.loads(
            text, object_pairs_hook=report._unique_fields, parse_constant=report._finite, parse_float=report._finite
        )
        if not isinstance(raw, dict) or not envelope <= raw.keys():
            raise Refused("invalid-batch")
        if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
            raise Refused("schema-version")
        source, rows = raw["provenance"], raw["candidates"]
        if not isinstance(source, dict) or not provenance <= source.keys():
            raise Refused("invalid-batch")
        if source["source_kind"] not in ("synthetic-fixture", "redacted-tracker-export"):
            raise Refused("invalid-batch")
        expected, repo = project_id(source["project_id"]), normalize_repo(source["repo"])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise Refused("invalid-batch")
        for key, value in report._entries(raw):
            if key.endswith("_at"):
                report._check_timestamp(value)
        if project is not None and project != expected:
            raise Refused("project-mismatch")
        _check_batch_project(raw, expected, repo)
        _check_batch_input(raw)
        if raw.keys() != envelope or source.keys() != provenance:
            raise Refused("invalid-batch")
        batch_digest = report.input_digest(raw)
        if digest is not None and digest != batch_digest:
            raise Refused("digest-mismatch")
        projects = ProjectIdentityRegistry.from_bindings((RepoBinding(expected, repo),))
        candidates = tuple(_parse_candidate(row, projects) for row in rows)
    except (ValueError, RecursionError):
        raise Refused("invalid-batch") from None

    exported_at = source["exported_at"]
    batch = Batch(expected, repo, source["source_kind"], exported_at, batch_digest, exported_at, 0, projects, candidates)
    return apply_batch_as_of(batch, exported_at if as_of is None else as_of)


@dataclass(frozen=True)
class Entry:
    candidate: Candidate
    status: EntryStatus
    reason: HoldReason | None
    required_qa: str
    protocol: str | None = None
    event_id: str | None = None


@dataclass(frozen=True)
class Selection:
    batch: Batch
    protocol_version: str
    entries: tuple[Entry, ...]
    counts: dict[str, int]

    @property
    def reconciled(self) -> bool:
        return (
            self.counts["eligible"] + self.counts["held"] + self.counts["duplicate"]
            == self.counts["total"]
            == len(self.entries)
        )


def _group_hex(digest: str) -> str:
    if not isinstance(digest, str) or not _RAW_HEX.fullmatch(digest):
        raise Refused("invalid-batch")
    return bytes.fromhex(digest).hex(":", 8 if len(digest) == 64 else 4)


def _plan_digest(plan: journey_challenge.Plan) -> str:
    return json.loads(journey_challenge.serialize(plan))["digest"]


def event_id(
    project: str, parent: str, intent_revision: str, journey: str, head: str, protocol: str
) -> str:
    payload = json.dumps(
        [project, parent, intent_revision, journey, head, protocol],
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode()).digest().hex(":", 8)


def select(batch: Batch, *, protocol_version: str = PROTOCOL_VERSION) -> Selection:
    if (
        not isinstance(protocol_version, str)
        or not protocol_version
        or any(ch.isspace() for ch in protocol_version)
        or report._unsafe(protocol_version)
    ):
        raise Refused("invalid-protocol")
    entries: list[Entry] = []
    seen: set[str] = set()
    for candidate in batch.candidates:
        if (
            candidate.implementation not in ("approved", "integrated", "pending")
            or type(candidate.scenarios) is not int
            or candidate.scenarios < 0
        ):
            raise Refused("invalid-batch")
        if candidate.implementation == "pending":
            entries.append(Entry(candidate, "held", "pending-implementation", candidate.required_qa))
            continue
        if candidate.scenarios == 0:
            entries.append(Entry(candidate, "held", "no-scenarios", candidate.required_qa))
            continue
        if (
            candidate.base is None
            or candidate.head is None
            or candidate.base == candidate.head
            or len(candidate.base) != 40
            or len(candidate.head) != 40
            or not isinstance(candidate.challenge, journey_challenge.Plan)
        ):
            raise Refused("invalid-batch")
        _group_hex(candidate.base)
        _group_hex(candidate.head)
        protocol = f"{protocol_version}:{_group_hex(_plan_digest(candidate.challenge))}"
        eid = event_id(
            candidate.project,
            candidate.parent,
            candidate.intent_revision,
            candidate.journey,
            candidate.head,
            protocol,
        )
        if eid in seen:
            entries.append(Entry(candidate, "duplicate", "duplicate-event", candidate.required_qa, protocol, eid))
        else:
            seen.add(eid)
            entries.append(Entry(candidate, "eligible", None, candidate.required_qa, protocol, eid))
    counts = {"total": len(entries), "eligible": 0, "held": 0, "duplicate": 0}
    for entry in entries:
        counts[entry.status] += 1
    return Selection(batch, protocol_version, tuple(entries), counts)


def dispatch_eligible(selection: Selection, runner: Callable[[Entry], T]) -> tuple[tuple[Entry, T | None], ...]:
    return tuple(
        (entry, runner(entry) if entry.status == "eligible" else None)
        for entry in selection.entries
    )


def selection_to_record(selection: Selection) -> dict:
    batch = selection.batch
    return {
        "provenance": {
            "source_kind": batch.source_kind,
            "project_id": batch.project,
            "repo": batch.repo,
            "exported_at": batch.exported_at,
            "as_of": batch.as_of,
            "as_of_excluded": batch.as_of_excluded,
            "input_digest": batch.input_digest,
            "mode": "offline-read-only",
            "protocol_version": selection.protocol_version,
        },
        "counts": dict(selection.counts),
        "entries": [
            {
                "project": entry.candidate.project,
                "repo": entry.candidate.repo,
                "parent": entry.candidate.parent,
                "journey": entry.candidate.journey,
                "intent_revision": entry.candidate.intent_revision,
                "implementation": entry.candidate.implementation,
                "scenarios": entry.candidate.scenarios,
                "required_qa": entry.required_qa,
                "status": entry.status,
                "reason": entry.reason,
                "base": _group_hex(entry.candidate.base) if entry.candidate.base is not None else None,
                "head": _group_hex(entry.candidate.head) if entry.candidate.head is not None else None,
                "merged_at": entry.candidate.merged_at,
                "protocol": entry.protocol,
                "event_id": entry.event_id,
            }
            for entry in selection.entries
        ],
    }


def _valid_adapter_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name == name.strip()
        and not any(ch.isspace() for ch in name)
        and "=" not in name
        and not report._unsafe(name)
    )


@dataclass(frozen=True)
class RegisteredAdapter:
    project: str
    adapter: journey_run.Adapter
    permitted: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        project_id(self.project)
        name = getattr(self.adapter, "name", None)
        if not _valid_adapter_name(name):
            raise ValueError(f"invalid adapter name: {name!r}")
        if not isinstance(self.permitted, frozenset) or any(
            not isinstance(item, str) or not item or item != item.strip() for item in self.permitted
        ):
            raise ValueError("permitted must be a frozenset of non-empty stripped strings")


@dataclass(frozen=True)
class AdapterCatalog:
    _entries: Mapping[str, RegisteredAdapter] = field(repr=False)

    def __post_init__(self) -> None:
        entries: dict[str, RegisteredAdapter] = {}
        for name, entry in self._entries.items():
            if not isinstance(entry, RegisteredAdapter):
                raise ValueError(f"expected RegisteredAdapter, got {type(entry).__name__}")
            if not _valid_adapter_name(name) or entry.adapter.name != name:
                raise ValueError(f"adapter name {entry.adapter.name!r} does not match key {name!r}")
            entries[name] = entry
        object.__setattr__(self, "_entries", MappingProxyType(entries))

    @classmethod
    def empty(cls) -> AdapterCatalog:
        return cls(MappingProxyType({}))

    @classmethod
    def from_adapters(cls, entries: Iterable[RegisteredAdapter]) -> AdapterCatalog:
        mapped: dict[str, RegisteredAdapter] = {}
        for entry in entries:
            if not isinstance(entry, RegisteredAdapter):
                raise ValueError(f"expected RegisteredAdapter, got {type(entry).__name__}")
            name = entry.adapter.name
            if name in mapped:
                raise ValueError(f"duplicate adapter name: {name!r}")
            mapped[name] = entry
        return cls(MappingProxyType(mapped))

    def get(self, name: str) -> RegisteredAdapter | None:
        if not isinstance(name, str) or not name:
            return None
        return self._entries.get(name)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._entries

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))


@dataclass
class _BrowserControlSession:
    binary: Path
    layout: str
    control_only: bool
    timeout: float
    _observation: dict | None = field(default=None, init=False, repr=False)
    _measured: bool = field(default=False, init=False)

    def reset(self) -> None:
        self._observation = None
        self._measured = False

    def read_state(self) -> Mapping[str, object]:
        return {"observed": self._measured}

    def _load(self) -> dict:
        sizes = (browser.CONTROL,) if self.control_only else (browser.CONTROL, browser.PHONE)
        try:
            records, _ = browser.run(self.binary, layouts=(self.layout,), sizes=sizes, timeout=self.timeout)
        except OSError:
            raise journey_run.Unavailable("loopback") from None
        for record in records:
            if record["status"] != "observed":
                raise journey_run.Unavailable(record.get("reason") or "chromium")
        control, measured = records[0], records[-1]
        problems = (
            browser._evidence(control, "control") if self.control_only else browser.check_record(measured, control)
        )
        if problems:
            raise journey_run.Unavailable("measurement")
        return measured

    def perform(self, step: str) -> journey_run.Effect:
        if step.casefold().startswith("load "):
            self._observation = self._load()
            width, height = self._observation["viewport"]
            return journey_run.Effect("read", f"loaded {width}x{height}")
        if step.casefold().startswith("record ") and self._observation is not None:
            grade = browser.evaluate(self._observation)
            png = base64.b64decode(self._observation["capture"]["png"], validate=True)
            self._measured = True
            return journey_run.Effect(
                "read", f"explanation={grade['explanation']} recovery={grade['recovery']}",
                artifact=png, failed=grade["verdict"] == "fail",
            )
        raise journey_run.Unavailable("unsupported-step")

    def release(self) -> None:
        self.reset()


class BrowserControlAdapter:
    name = CONTROL_ADAPTER_NAME
    isolated = True
    effects = frozenset({"read"})

    def __init__(
        self,
        *,
        chrome_path: Path | str | None = None,
        revisions: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._chrome_path = Path(chrome_path) if chrome_path is not None else None
        self._revisions = CONTROL_REVISIONS if revisions is None else MappingProxyType(dict(revisions))
        self._timeout = timeout

    def open(
        self, target: journey_run.Target, fixtures: frozenset[str], brief: journey_run.VerifierBrief
    ) -> journey_run.Session:
        layout = self._revisions.get(target.revision)
        if target.repo != CONTROL_REPO or layout not in browser.LAYOUTS:
            raise journey_run.Unavailable("revision")
        try:
            binary = verify_dashboard.find_chrome(self._chrome_path)
        except verify_dashboard.SetupError:
            raise journey_run.Unavailable("chromium") from None
        steps = brief.arm.steps
        control_only = bool(steps) and "shortest" in steps[0].casefold()
        return _BrowserControlSession(binary, layout, control_only, self._timeout)


def default_adapter_catalog(
    *, chrome_path: Path | str | None = None, revisions: Mapping[str, str] | None = None, timeout: float = 15.0
) -> AdapterCatalog:
    adapter = BrowserControlAdapter(chrome_path=chrome_path, revisions=revisions, timeout=timeout)
    return AdapterCatalog.from_adapters([RegisteredAdapter(CONTROL_PROJECT, adapter, frozenset({"chromium"}))])


DEFAULT_ADAPTER_CATALOG = default_adapter_catalog()


def parse_adapter_bindings(specs: Iterable[str] | None) -> dict[str, str]:
    if specs is None:
        return {}
    if isinstance(specs, (str, bytes)):
        raise Refused("invalid-adapter-binding")
    bindings: dict[str, str] = {}
    for spec in specs:
        if not isinstance(spec, str) or spec.count("=") != 1:
            raise Refused("invalid-adapter-binding")
        raw_project, name = spec.split("=", 1)
        try:
            pid = project_id(raw_project)
        except ProjectIdentityError:
            raise Refused("invalid-adapter-binding") from None
        if not _valid_adapter_name(name):
            raise Refused("invalid-adapter-binding")
        if pid in bindings:
            raise Refused("duplicate-adapter-binding")
        bindings[pid] = name
    return bindings


def resolve_adapter(
    project: str,
    bindings: Mapping[str, str],
    catalog: AdapterCatalog = DEFAULT_ADAPTER_CATALOG,
) -> RegisteredAdapter | None:
    try:
        target = project_id(project)
    except ProjectIdentityError:
        raise Refused("invalid-adapter-binding") from None
    if not isinstance(bindings, Mapping):
        raise Refused("invalid-adapter-binding")
    resolved: dict[str, RegisteredAdapter] = {}
    for raw_project, adapter_name in bindings.items():
        try:
            bound_project = project_id(raw_project)
        except ProjectIdentityError:
            raise Refused("invalid-adapter-binding") from None
        if not _valid_adapter_name(adapter_name):
            raise Refused("invalid-adapter-binding")
        registered = catalog.get(adapter_name)
        if registered is None:
            raise Refused("unknown-adapter")
        if registered.project != bound_project:
            raise Refused("foreign-adapter")
        resolved[bound_project] = registered
    return resolved.get(target)


def _blocked_roots() -> tuple[Path, ...]:
    roots: list[Path] = [ROOT, ROOT.resolve()]
    for env_name in ("ORCH_STATE_DIR", "ORCH_DASHBOARD_DIR"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            expanded = Path(raw).expanduser().absolute()
            roots.append(expanded)
            roots.append(expanded.resolve())
    return tuple(roots)


def _coerce_path(path: Path | str) -> Path:
    if isinstance(path, str):
        if not path or not path.strip() or "\x00" in path:
            raise Refused("unsafe-output-dir")
        return Path(path)
    if isinstance(path, Path):
        if not str(path) or "\x00" in str(path):
            raise Refused("unsafe-output-dir")
        return path
    raise Refused("unsafe-output-dir")


def _check_safe_location(path: Path | str) -> Path:
    raw = _coerce_path(path)
    try:
        expanded = raw.expanduser().absolute()
        lexical = Path(os.path.normpath(expanded))
        resolved = verify_dashboard.safe_path(expanded)
        blocked = _blocked_roots()
    except (verify_dashboard.SetupError, OSError, RuntimeError):
        raise Refused("unsafe-output-dir") from None
    for root in blocked:
        if expanded.is_relative_to(root) or lexical.is_relative_to(root) or resolved.is_relative_to(root):
            raise Refused("unsafe-output-dir")
    return resolved


def validate_out_dir(path: Path | str) -> Path:
    resolved = _check_safe_location(path)
    for ancestor in (resolved, *resolved.parents):
        if ancestor.exists():
            if not ancestor.is_dir():
                raise Refused("unsafe-output-dir")
            break
    return resolved


class FileStore:
    def __init__(self, root: Path | str) -> None:
        self.root = validate_out_dir(root)

    def _resolve(self, key: str) -> Path:
        if not isinstance(key, str) or _ARTIFACT_KEY.fullmatch(key) is None:
            raise Refused("unsafe-artifact-key")
        parts = key.split("/")
        if any(part in (".", "..") for part in parts):
            raise Refused("unsafe-artifact-key")
        current = self.root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise Refused("unsafe-artifact-key")
        try:
            resolved = current.resolve()
        except (OSError, RuntimeError):
            raise Refused("unsafe-artifact-key") from None
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise Refused("unsafe-artifact-key")
        return resolved

    def put(self, key: str, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise TypeError("artifact data must be bytes")
        target = self._resolve(key)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        parent = self.root
        for part in target.relative_to(self.root).parts[:-1]:
            parent = parent / part
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise Refused("unsafe-artifact-key")
            parent.mkdir(mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
        if target.is_symlink() or target.is_dir():
            raise Refused("unsafe-artifact-key")
        self._write_atomic(target, data)

    @staticmethod
    def _write_atomic(target: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        tmp_path = Path(tmp_name)
        try:
            try:
                handle = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            with suppress(OSError):
                tmp_path.unlink()
            raise

    def fetch(self, key: str) -> bytes | None:
        target = self._resolve(key)
        if target.is_symlink() or target.is_dir():
            raise Refused("unsafe-artifact-key")
        if not target.exists():
            return None
        if not target.is_file():
            raise Refused("unsafe-artifact-key")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR):
                raise Refused("unsafe-artifact-key") from None
            raise
        with os.fdopen(fd, "rb") as handle:
            return handle.read()


def _freeze_mapping(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_mapping(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_freeze_mapping(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_freeze_mapping(item) for item in value)
    return value


@dataclass(frozen=True)
class LedgerState:
    project: str | None
    completed: Mapping[str, Mapping[str, object]]
    incomplete_attempts: Mapping[str, tuple[int, ...]]
    next_attempts: Mapping[str, int]
    records: int = 0
    bases: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.project is not None:
            project_id(self.project)
        frozen_completed = MappingProxyType({eid: _freeze_mapping(rec) for eid, rec in self.completed.items()})
        frozen_incomplete = MappingProxyType(
            {eid: tuple(attempts) for eid, attempts in self.incomplete_attempts.items()}
        )
        frozen_next = MappingProxyType(dict(self.next_attempts))
        object.__setattr__(self, "completed", frozen_completed)
        object.__setattr__(self, "incomplete_attempts", frozen_incomplete)
        object.__setattr__(self, "next_attempts", frozen_next)
        object.__setattr__(self, "bases", MappingProxyType(dict(self.bases)))


@dataclass(frozen=True)
class EntryOutcome:
    verdict: str
    completed: bool
    complete: bool
    attribution: str | None = None
    unavailable: tuple[str, ...] = ()
    incomplete_reasons: tuple[str, ...] = ()
    artifacts_verified: int = 0
    scope: Literal["control"] = field(default="control", init=False)
    rehearsal: Literal[True] = field(default=True, init=False)

    def __post_init__(self) -> None:
        if self.completed and not self.complete:
            raise ValueError("completed outcome requires complete=True")


def _incomplete_reasons(
    result: journey_run.RunResult, assessment: journey_assessment.Assessment
) -> tuple[str, ...]:
    reasons: set[str] = {attempt.status for attempt in result.attempts if attempt.status != "passed"}
    reasons.update(
        finding.status
        for finding in assessment.findings
        if finding.status not in ("passed", "unrepeated")
    )
    reasons.update(f"refused:{refusal.reason}" for refusal in assessment.refused)
    if reasons:
        return tuple(sorted(reasons))
    if not any(finding.status == "unrepeated" for finding in assessment.findings):
        return ("incomplete",)
    return ("unrepeated",)


def _is_clean_subject_attempt(attempt: journey_run.Attempt) -> bool:
    return (
        attempt.status == "passed"
        and not attempt.material_failure
        and attempt.persisted not in ("broken", "unproven")
        and not any(effect.failed for effect in attempt.effects)
        and not attempt.environment.simulated
    )


def _map_run_result(result: journey_run.RunResult) -> EntryOutcome:
    artifacts_verified = sum(
        1
        for attempt in result.attempts
        for artifact in attempt.artifacts
        if artifact.status == "verified"
    )
    if result.rejected:
        return EntryOutcome(
            verdict=f"rejected({result.rejected})",
            completed=False,
            complete=False,
            incomplete_reasons=(result.rejected,),
            artifacts_verified=artifacts_verified,
        )

    assessment = result.assessment
    if assessment is None:
        return EntryOutcome(
            verdict="inconclusive",
            completed=False,
            complete=result.complete,
            incomplete_reasons=("no-arms",),
            artifacts_verified=artifacts_verified,
        )

    unavailable_attempts = [attempt for attempt in result.attempts if attempt.status == "unavailable"]
    unavailable_deps = tuple(
        sorted(
            {
                dep.strip()
                for attempt in unavailable_attempts
                for dep in attempt.unavailable
                if isinstance(dep, str) and dep.strip()
            }
        )
    )
    if unavailable_attempts and not unavailable_deps:
        unavailable_deps = ("unknown",)

    if assessment.outcome == "contradicted":
        attribution = next(
            (
                finding.attribution
                for finding in assessment.findings
                if finding.material and finding.status == "failed"
            ),
            None,
        )
        incomplete_reasons: tuple[str, ...] = ()
        if not result.complete:
            reasons = sorted(
                {attempt.status for attempt in result.attempts if attempt.status != "passed"}
                | {f"refused:{refusal.reason}" for refusal in assessment.refused}
            )
            incomplete_reasons = tuple(reasons) or ("incomplete",)
        return EntryOutcome(
            verdict="contradicted",
            completed=result.complete,
            complete=result.complete,
            attribution=attribution,
            unavailable=unavailable_deps,
            incomplete_reasons=incomplete_reasons,
            artifacts_verified=artifacts_verified,
        )

    if unavailable_attempts:
        return EntryOutcome(
            verdict=f"unavailable({','.join(unavailable_deps)})",
            completed=False,
            complete=result.complete,
            unavailable=unavailable_deps,
            incomplete_reasons=_incomplete_reasons(result, assessment),
            artifacts_verified=artifacts_verified,
        )

    subject_attempts = [attempt for attempt in result.attempts if attempt.role == "subject"]
    all_attempts_passed = all(attempt.status == "passed" for attempt in result.attempts)
    clean_subject_attempts = (
        bool(subject_attempts)
        and result.first_failure is None
        and all(_is_clean_subject_attempt(attempt) for attempt in subject_attempts)
    )
    unrepeated_supported = (
        all(
            finding.status in ("passed", "unrepeated") and not finding.material
            for finding in assessment.findings
        )
        and all(
            attempt.artifacts
            and all(
                artifact.status == "verified" and artifact.verification.status == "verified"
                for artifact in attempt.artifacts
            )
            for attempt in result.attempts
        )
    )
    if (
        result.complete
        and not assessment.refused
        and bool(assessment.findings)
        and all_attempts_passed
        and clean_subject_attempts
        and (assessment.outcome == "verified" or unrepeated_supported)
    ):
        return EntryOutcome(
            verdict="supported",
            completed=True,
            complete=True,
            artifacts_verified=artifacts_verified,
        )

    return EntryOutcome(
        verdict="inconclusive",
        completed=False,
        complete=result.complete,
        incomplete_reasons=_incomplete_reasons(result, assessment),
        artifacts_verified=artifacts_verified,
    )


def execute_entry(
    entry: Entry,
    registered: RegisteredAdapter | None,
    store: journey_run.ArtifactStore,
    *,
    projects: ProjectIdentityRegistry,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], int] = lambda: int(time.time()),
) -> EntryOutcome:
    candidate = entry.candidate
    case, plan = candidate.case, candidate.challenge
    if (
        entry.status != "eligible"
        or case is None
        or plan is None
        or candidate.intent is None
        or candidate.base is None
        or candidate.head is None
    ):
        raise Refused("invalid-batch")
    if registered is None:
        return EntryOutcome(
            verdict="unavailable(adapter)", completed=False, complete=False,
            unavailable=("adapter",), incomplete_reasons=("no-adapter",),
        )
    if registered.project != candidate.project:
        raise Refused("foreign-adapter")
    missing = tuple(sorted(set(case.dependencies) - registered.permitted))
    if missing:
        return EntryOutcome(
            verdict=f"unavailable({','.join(missing)})", completed=False, complete=False,
            unavailable=missing, incomplete_reasons=("missing-dependency",),
        )

    environment = journey_case.Environment(
        permitted=tuple(sorted(registered.permitted)), fixtures=tuple(sorted(plan.challenge.fixtures)),
    )
    view, _ = journey_case.blind(case, environment, journey_case.Claims())
    request = journey_run.RunRequest(
        case=case,
        view=view,
        plan=plan,
        subject=Subject(candidate.repo, candidate.base, candidate.head),
        projects=projects,
        adapter=registered.adapter.name,
        verifier=VERIFIER_ID,
        author=candidate.builder or "",
        clock=clock,
        snapshot=candidate.intent,
        store=store,
        now=now,
    )
    registry = journey_run.Registry.from_adapters((registered.adapter,))
    return _map_run_result(journey_run.run(request, registry))


def _is_nonempty_stripped_str(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _validate_ledger_record(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        raise Refused("invalid-ledger")
    record = dict(raw)
    if type(record.get("version")) is not int or record["version"] != LEDGER_VERSION:
        raise Refused("invalid-ledger")
    event = record.get("event")
    project = record.get("project")
    if not isinstance(project, str):
        raise Refused("invalid-ledger")
    try:
        project_id(project)
    except ProjectIdentityError:
        raise Refused("invalid-ledger") from None
    eid = record.get("event_id")
    attempt = record.get("attempt")
    if not isinstance(eid, str) or _GROUPED_SHA256.fullmatch(eid) is None:
        raise Refused("invalid-ledger")
    if type(attempt) is not int or attempt < 1:
        raise Refused("invalid-ledger")

    if event == "started":
        if record.keys() != _LEDGER_STARTED_FIELDS:
            raise Refused("invalid-ledger")
        protocol = record["protocol"]
        if (
            not isinstance(protocol, str)
            or not protocol
            or any(ch.isspace() for ch in protocol)
            or not protocol.isprintable()
        ):
            raise Refused("invalid-ledger")
        for revision in (record["base"], record["head"]):
            if not isinstance(revision, str) or _GROUPED_SHA1.fullmatch(revision) is None:
                raise Refused("invalid-ledger")
        return record

    if event == "finished":
        if record.keys() != _LEDGER_FINISHED_FIELDS:
            raise Refused("invalid-ledger")
        completed = record["completed"]
        complete = record["complete"]
        if type(completed) is not bool or type(complete) is not bool or (completed and not complete):
            raise Refused("invalid-ledger")
        if not _is_nonempty_stripped_str(record["verdict"]):
            raise Refused("invalid-ledger")
        if record["scope"] != "control" or record["rehearsal"] is not True:
            raise Refused("invalid-ledger")
        attribution = record["attribution"]
        if attribution is not None and not _is_nonempty_stripped_str(attribution):
            raise Refused("invalid-ledger")
        for list_field in ("unavailable", "incomplete_reasons"):
            items = record[list_field]
            if not isinstance(items, list) or not all(_is_nonempty_stripped_str(item) for item in items):
                raise Refused("invalid-ledger")
        artifacts_verified = record["artifacts_verified"]
        if type(artifacts_verified) is not int or artifacts_verified < 0:
            raise Refused("invalid-ledger")
        return record

    raise Refused("invalid-ledger")


def _validate_ledger_path(path: Path | str) -> Path:
    raw = _coerce_path(path)
    if raw == raw.parent or raw.name in ("", ".", ".."):
        raise Refused("unsafe-output-dir")
    expanded = raw.expanduser().absolute()
    parent = validate_out_dir(expanded.parent)
    _check_safe_location(expanded)
    target = parent / expanded.name
    if expanded.is_symlink() or target.is_symlink() or target.is_dir():
        raise Refused("unsafe-output-dir")
    if target.exists() and not target.is_file():
        raise Refused("unsafe-output-dir")
    return target


def append_ledger(path: Path, record: Mapping[str, object]) -> None:
    target = _validate_ledger_path(path)
    validated = _validate_ledger_record(record)
    line = _canonical(validated)
    report.check_output(line)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise Refused("unsafe-output-dir") from None
        raise
    try:
        try:
            handle = os.fdopen(fd, "ab")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write((line + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise Refused("unsafe-output-dir") from None
        raise


def load_ledger(path: Path, *, project: str | None = None) -> LedgerState:
    target = _validate_ledger_path(path)
    expected_project: str | None = None
    if project is not None:
        try:
            expected_project = project_id(project)
        except ProjectIdentityError:
            raise Refused("project-mismatch") from None
    if not target.exists():
        return LedgerState(None, {}, {}, {}, 0)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return LedgerState(None, {}, {}, {}, 0)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise Refused("unsafe-output-dir") from None
        raise
    with os.fdopen(fd, "rb") as handle:
        raw_bytes = handle.read()
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("invalid-ledger") from None
    if not text:
        return LedgerState(None, {}, {}, {}, 0)
    lines = text.split("\n")
    if text.endswith("\n"):
        lines = lines[:-1]

    ledger_project: str | None = None
    last_attempt: dict[str, int] = {}
    open_attempt: dict[str, int] = {}
    completed: dict[str, dict[str, object]] = {}
    incomplete: dict[str, list[int]] = {}
    bases: dict[str, str] = {}
    count = 0

    for line in lines:
        if not line or not line.strip():
            raise Refused("invalid-ledger")
        try:
            parsed = json.loads(
                line,
                object_pairs_hook=report._unique_fields,
                parse_constant=report._finite,
                parse_float=report._finite,
            )
        except (Refused, ValueError, RecursionError):
            raise Refused("invalid-ledger") from None
        record = _validate_ledger_record(parsed)
        report.check_output(line)
        rec_project = str(record["project"])
        if expected_project is not None and rec_project != expected_project:
            raise Refused("project-mismatch")
        if ledger_project is None:
            ledger_project = rec_project
        elif ledger_project != rec_project:
            raise Refused("project-mismatch")

        eid = str(record["event_id"])
        attempt = int(record["attempt"])
        if record["event"] == "started":
            if eid in completed or attempt != last_attempt.get(eid, 0) + 1:
                raise Refused("invalid-ledger")
            if bases.setdefault(eid, str(record["base"])) != record["base"]:
                raise Refused("invalid-ledger")
            if eid in open_attempt:
                incomplete.setdefault(eid, []).append(open_attempt.pop(eid))
            last_attempt[eid] = attempt
            open_attempt[eid] = attempt
        else:
            if open_attempt.get(eid) != attempt:
                raise Refused("invalid-ledger")
            del open_attempt[eid]
            if record["completed"] is True:
                completed[eid] = record
            else:
                incomplete.setdefault(eid, []).append(attempt)
        count += 1

    for eid, attempt in open_attempt.items():
        incomplete.setdefault(eid, []).append(attempt)
    next_attempts = {eid: attempt + 1 for eid, attempt in last_attempt.items()}
    return LedgerState(
        ledger_project,
        completed,
        {eid: tuple(attempts) for eid, attempts in incomplete.items()},
        next_attempts,
        count,
        bases,
    )


def _write_json_atomic(path: Path | str, record: Mapping[str, object]) -> None:
    target = _validate_ledger_path(path)
    text = json.dumps(record, sort_keys=True, indent=2, allow_nan=False)
    report.check_output(text)
    FileStore(target.parent).put(target.name, (text + "\n").encode("utf-8"))


_OUTCOME_FIELDS = (
    "verdict", "completed", "complete", "attribution", "unavailable", "incomplete_reasons", "artifacts_verified",
)


def _finished_record(eid: str, attempt: int | None, project: str, outcome: EntryOutcome) -> dict[str, object]:
    return {
        "version": LEDGER_VERSION,
        "event": "finished",
        "project": project,
        "event_id": eid,
        "attempt": attempt,
        "completed": outcome.completed,
        "complete": outcome.complete,
        "verdict": outcome.verdict,
        "scope": outcome.scope,
        "rehearsal": outcome.rehearsal,
        "attribution": outcome.attribution,
        "unavailable": list(outcome.unavailable),
        "incomplete_reasons": list(outcome.incomplete_reasons),
        "artifacts_verified": outcome.artifacts_verified,
    }


def run_batch(
    batch: Batch,
    *,
    out_dir: Path | str,
    rehearsal: bool,
    adapters: Mapping[str, str] | Iterable[str] | None = None,
    catalog: AdapterCatalog = DEFAULT_ADAPTER_CATALOG,
    protocol_version: str = PROTOCOL_VERSION,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], int] = lambda: int(time.time()),
) -> dict:
    if rehearsal is not True:
        raise Refused("rehearsal-required")
    out = validate_out_dir(out_dir)
    ledger_path = _validate_ledger_path(out / "ledger.jsonl")
    results_path = _validate_ledger_path(out / "results.json")
    store = FileStore(out / "artifacts")
    bindings = adapters if isinstance(adapters, Mapping) else parse_adapter_bindings(adapters)
    registered = resolve_adapter(batch.project, bindings, catalog)
    selection = select(batch, protocol_version=protocol_version)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    lock_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("output-busy") from None
        return _run_locked_batch(
            batch, selection, store, registered, ledger_path, results_path, clock=clock, now=now
        )
    finally:
        os.close(lock_fd)


def _run_locked_batch(
    batch: Batch,
    selection: Selection,
    store: FileStore,
    registered: RegisteredAdapter | None,
    ledger_path: Path,
    results_path: Path,
    *,
    clock: Callable[[], float],
    now: Callable[[], int],
) -> dict:
    ledger = load_ledger(ledger_path, project=batch.project)
    for entry in selection.entries:
        recorded = ledger.bases.get(str(entry.event_id))
        if entry.status == "eligible" and recorded not in (None, _group_hex(str(entry.candidate.base))):
            raise Refused("base-mismatch")

    record = selection_to_record(selection)
    tally = {"executed": 0, "already-finished": 0, "missing-adapter": 0}
    verdicts: dict[str, int] = {}
    completed = 0
    for entry, row in zip(selection.entries, record["entries"], strict=True):
        if entry.status != "eligible":
            row.update(
                dict.fromkeys(_OUTCOME_FIELDS), unavailable=[], incomplete_reasons=[],
                execution=entry.status, attempt=None, prior_incomplete_attempts=[],
            )
            continue
        eid = str(entry.event_id)
        prior = list(ledger.incomplete_attempts.get(eid, ()))
        if eid in ledger.completed:
            execution, finished = "already-finished", ledger.completed[eid]
        elif registered is None:
            outcome = execute_entry(entry, None, store, projects=batch.projects, clock=clock, now=now)
            execution, finished = "missing-adapter", _finished_record(eid, None, batch.project, outcome)
        else:
            attempt = ledger.next_attempts.get(eid, 1)
            append_ledger(ledger_path, {
                "version": LEDGER_VERSION, "event": "started", "project": batch.project, "event_id": eid,
                "attempt": attempt, "protocol": entry.protocol, "base": _group_hex(str(entry.candidate.base)),
                "head": _group_hex(str(entry.candidate.head)),
            })
            outcome = execute_entry(entry, registered, store, projects=batch.projects, clock=clock, now=now)
            finished = _finished_record(eid, attempt, batch.project, outcome)
            append_ledger(ledger_path, finished)
            execution = "executed"
        row.update({key: finished[key] for key in _OUTCOME_FIELDS})
        row.update(execution=execution, attempt=finished["attempt"], prior_incomplete_attempts=prior)
        tally[execution] += 1
        verdicts[str(finished["verdict"])] = verdicts.get(str(finished["verdict"]), 0) + 1
        completed += finished["completed"] is True

    final = load_ledger(ledger_path, project=batch.project)
    record["provenance"].update(
        mode="offline-rehearsal", scope="control", rehearsal=True, verifier=VERIFIER_ID,
        adapter=registered.adapter.name if registered is not None else None,
    )
    record["counts"].update(
        executed=tally["executed"],
        already_finished=tally["already-finished"],
        missing_adapter=tally["missing-adapter"],
        completed=completed,
        incomplete=selection.counts["eligible"] - completed,
        verdicts=dict(sorted(verdicts.items())),
    )
    record["unresolved_incomplete"] = sorted(set(final.incomplete_attempts) - set(final.completed))
    _write_json_atomic(results_path, record)
    return record


def build_control_batch(*, exported_at: str = CONTROL_EXPORTED_AT) -> dict:
    projects = ProjectIdentityRegistry.from_bindings((RepoBinding(CONTROL_PROJECT, CONTROL_REPO),))
    outcome = "A reporter opens upload report, triggers upload and sees recovery guidance."
    criterion = Criterion("ac-1", outcome)
    scenario = Scenario("qa-1", criterion.id, "", outcome, None, ())
    intent = Intent(scenario, "", frozenset({"hidden-content"}), frozenset({"long-text"}), "local", "read")
    transition = journey_challenge.Transition("upload", "trigger upload", "hidden-content")
    request = journey_challenge.Request(intent, (transition,), "fresh-browser-profile", 1200)
    plan = journey_challenge.plan(request, Budget(2))
    if isinstance(plan, journey_challenge.Skipped):
        raise Refused("invalid-challenge")

    candidates = []
    for index, (state, head) in enumerate(CONTROL_HEADS.items(), start=1):
        parent = f"ctrl-{index}"
        evidence = CriteriaEvidence(parent, None, "issue", None, "", (criterion,), None, (criterion.id,))
        snapshot = intent_snapshot.freeze(evidence)
        journey = journey_case.Journey(
            snapshot.requirements[0].id, "a reporter", "opens upload report", "triggers upload",
            "sees recovery guidance", ("chromium",),
        )
        case = journey_case.freeze_case(
            [journey_case.Node(CONTROL_PROJECT, snapshot)], journey, Subject(CONTROL_REPO, CONTROL_BASE, head), projects
        )
        candidates.append({
            "parent": parent, "journey": f"recovery.{state}", "project": CONTROL_PROJECT, "repo": CONTROL_REPO,
            "intent_revision": snapshot.revision, "implementation": "approved", "scenarios": 1, "required_qa": "pass",
            "base": CONTROL_BASE, "head": head, "builder": "control-fixture",
            "intent": intent_snapshot.to_record(snapshot), "case": journey_case.to_record(case),
            "challenge": json.loads(journey_challenge.serialize(plan)),
        })
    return {
        "schema_version": 1,
        "provenance": {
            "source_kind": "synthetic-fixture", "project_id": CONTROL_PROJECT, "repo": CONTROL_REPO,
            "exported_at": exported_at,
        },
        "candidates": candidates,
    }


def write_control_batch(out_path: Path | str, *, exported_at: str = CONTROL_EXPORTED_AT) -> dict:
    target = _validate_ledger_path(out_path)
    raw = build_control_batch(exported_at=exported_at)
    text = _canonical(raw) + "\n"
    batch = load_batch(text, project=CONTROL_PROJECT)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    FileStore._write_atomic(target, text.encode("utf-8"))
    return {
        "provenance": {**raw["provenance"], "input_digest": batch.input_digest},
        "adapter": CONTROL_ADAPTER_NAME,
        "candidates": [
            {"parent": row["parent"], "journey": row["journey"],
             "base": _group_hex(row["base"]), "head": _group_hex(row["head"])}
            for row in raw["candidates"]
        ],
    }


def _add_batch_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--batch", type=Path, required=True, help="frozen v1 journey batch JSON")
    subparser.add_argument("--project", help="expected project ID")
    subparser.add_argument("--as-of", help="inclusive UTC cutoff (defaults to exported_at)")
    subparser.add_argument("--digest", help="expected colon-grouped input digest")


def _read_batch(args: argparse.Namespace) -> Batch:
    try:
        text = args.batch.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise Refused("unreadable") from None
    return load_batch(text, project=args.project, as_of=args.as_of, digest=args.digest)


def main(argv: list[str] | None = None, catalog: AdapterCatalog | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline independent journey verification batch CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    control_parser = subparsers.add_parser("control-batch", help="Write a frozen synthetic browser control batch.")
    control_parser.add_argument("--out", metavar="PATH", required=True, help="private batch file")
    select_parser = subparsers.add_parser(
        "select", help="Select eligible journey verification checks from a frozen batch."
    )
    _add_batch_args(select_parser)
    run_parser = subparsers.add_parser(
        "run", help="Run offline rehearsal journey verification checks from a frozen batch."
    )
    _add_batch_args(run_parser)
    run_parser.add_argument("--out", metavar="PATH", required=True, help="private output directory")
    run_parser.add_argument("--rehearsal", action="store_true", help="acknowledge offline rehearsal mode")
    run_parser.add_argument("--adapter", action="append", metavar="PROJECT=NAME", help="operator adapter binding")
    run_parser.add_argument("--chrome", type=Path, metavar="PATH", help="local Chromium executable")
    run_parser.add_argument("--protocol-version", default=PROTOCOL_VERSION, help="verification protocol version")
    args = parser.parse_args(argv)
    try:
        if args.command == "control-batch":
            record = write_control_batch(args.out)
        elif args.command == "select":
            record = selection_to_record(select(_read_batch(args)))
        else:
            record = run_batch(
                _read_batch(args),
                out_dir=args.out,
                rehearsal=args.rehearsal,
                adapters=args.adapter,
                catalog=default_adapter_catalog(chrome_path=args.chrome) if catalog is None else catalog,
                protocol_version=args.protocol_version,
            )
        out = json.dumps(record, sort_keys=True, indent=2, allow_nan=False)
        report.check_output(out)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
