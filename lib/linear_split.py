from __future__ import annotations

import fcntl
import hashlib
import json
import os
import posixpath
import re
import stat
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar

from lib.evidence.criteria import CriteriaEvidence, Criterion, criteria_evidence
from lib.factory_md import RECOMMENDED_MAX_DEPTH, effective_estimate, padded_estimate, padding_text
from lib.feeder.runner import validate_linear_branch
from lib.feeder.template import BODY_LIMIT, parse_intake
from lib.feeder_gates import (
    GateLines,
    github_refs,
    matches_at_or_under,
    parse_gate_lines,
    path_matches,
    touches_globs,
    unfenced_lines,
)
from lib.followups import (
    HEADING,
    SplitPart,
    approved_design_refs,
    split_bounds,
    split_criteria,
    split_design_ref_field,
    split_goal,
    split_scope,
    split_write_paths,
)
from lib.handoff import plan_deletions, plan_estimate
from lib.intent_snapshot import freeze
from lib.journeys import qa_tag
from lib.orch_yml import Approvals, Project
from lib.split_coverage import (
    Claim,
    CoverageReport,
    Deferral,
    check_coverage,
    check_split_claims,
    claims_from_child,
    claims_from_criteria,
)

if TYPE_CHECKING:
    from lib.factory_md import FactoryConfig
    from lib.initiative_requirements import Initiative
    from lib.journeys import Journey

SCHEMA_VERSION = 1
DECISION_STATE = "waiting-max-size"
LINEAR_ISSUE_ID_QUERY = "query($issue: String!) { issue(id: $issue) { id identifier } }"

AncestryKind = Literal["split", "followup"]
_ANCESTRY_KINDS = frozenset(("split", "followup"))
Risk = Literal["low", "high"]
_RISKS = frozenset(("low", "high"))
_LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")
_PART_ID = re.compile(r"part-[1-9][0-9]*")
_MARKER_SOURCE = re.compile(r"(?!.*--)[A-Za-z0-9][A-Za-z0-9._:-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHILD_MARKER = re.compile(r"<!-- orch-linear-split source=(\S+) proposal=(\S+) part=(\S+) -->")
_CHILD_MARKER_LINE = re.compile(r"\s*<!--\s*orch-linear-split(?![\w-])", re.IGNORECASE)
_RETURNED_KEYS = {
    "issue_id": ("id", "issue_id"),
    "identifier": ("identifier",),
    "title": ("title",),
    "description": ("description",),
    "project_id": ("project", "project_id"),
    "team_id": ("team", "team_id"),
    "assignee_id": ("assignee", "assignee_id"),
    "git_branch_name": ("gitBranchName", "git_branch_name"),
}
_RETURNED_OBJECTS = frozenset(("project", "team", "assignee"))
_PART_REF = re.compile(r"(?:parts?\s*)?(0|[1-9][0-9]*)", re.IGNORECASE)
_DEPENDS_SEPARATOR = re.compile(r"\s*,\s*(?:(?:and|&)\s+)?|\s+and\s+|\s*&\s*", re.IGNORECASE)
_SPLIT_DEPENDS = re.compile(
    r"(?:(?:[-*+]|\d+[.)])\s+)?(?:estimate:(?:.*?(?:[.,;|)\u2013\u2014]|\s-)\s*|\s*\d\S*\s+))?"
    r"(?:\*\*|__)?depends\s+on(?:\*\*|__)?\s*:(?:\*\*|__)?(.*)",
    re.IGNORECASE,
)
_SPLIT_CRITERION = re.compile(r"ac-[1-9][0-9]*:.*\w", re.IGNORECASE)
_SPLIT_RESTRICTION = re.compile(
    r"(?:(?:[-*+]|\d+[.)])\s+)?"
    r"(?P<field>(?:[*_]+\s*)?(?P<name>touches|risk|requires|design\s+ref)[\s*_]*:(?P<value>.*))",
    re.IGNORECASE,
)
_RISK_WORD = re.compile(r"[\s*_`]*(low|high)(?![a-z0-9-])", re.IGNORECASE)
_AC_LABEL = re.compile(r"(?P<mark>[*_`]*)\s*ac-\d+", re.IGNORECASE)
_CLOSED_STATE_TYPES = frozenset(("completed", "canceled"))
_MARKDOWN_ACTIVE = re.compile(r"[\\`*_\[\]<>&#~]")
_T = TypeVar("_T")


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _require_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, got {type(value).__name__}")
    return value


def _require_nonempty(value: object, name: str) -> str:
    text = _require_str(value, name)
    if not text.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return text


def _require_line(value: object, name: str) -> str:
    text = _require_nonempty(value, name)
    if text.splitlines() != [text]:
        raise ValueError(f"{name} must be a single line, got {text!r}")
    return text


def _require_match(value: object, name: str, pattern: re.Pattern[str]) -> str:
    text = _require_str(value, name)
    if not pattern.fullmatch(text):
        raise ValueError(f"{name} must match {pattern.pattern}, got {text!r}")
    return text


def _optional_str(value: object, name: str) -> str | None:
    return None if value is None else _require_str(value, name)


def _require_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _optional_nonempty(value: object, name: str) -> str | None:
    return None if value is None else _require_nonempty(value, name)


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _optional_int(value: object, name: str) -> int | None:
    return None if value is None else _require_int(value, name)


def _freeze_tuple(values: Iterable[_T], name: str) -> tuple[_T, ...]:
    if isinstance(values, (str, bytes, bytearray)):
        raise TypeError(f"{name} must be an iterable of items, not {type(values).__name__}")
    if not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable, got {type(values).__name__}")
    return tuple(values)


def _freeze_items(values: Iterable[_T], name: str, item_type: type[_T]) -> tuple[_T, ...]:
    items = _freeze_tuple(values, name)
    for item in items:
        if not isinstance(item, item_type):
            raise TypeError(f"{name} items must be {item_type.__name__}, got {type(item).__name__}")
    return items


def _sorted_set(values: Iterable[str], name: str) -> list[str]:
    return sorted(set(_freeze_items(values, name, str)))


def _freeze_ancestry(
    mapping: Mapping[str, Iterable[LinearAncestryEdge]],
) -> MappingProxyType[str, tuple[LinearAncestryEdge, ...]]:
    if not isinstance(mapping, Mapping):
        raise TypeError(f"ancestry must be a Mapping, got {type(mapping).__name__}")
    frozen: dict[str, tuple[LinearAncestryEdge, ...]] = {}
    for key, raw_edges in mapping.items():
        _require_nonempty(key, "ancestry key")
        frozen[key] = _freeze_items(raw_edges, f"ancestry[{key!r}]", LinearAncestryEdge)
        for edge in frozen[key]:
            if edge.child_key != key:
                raise ValueError(f"ancestry[{key!r}] has an edge for child {edge.child_key!r}")
    return MappingProxyType(frozen)


def _to_jsonable(value: object) -> Any:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is dict:
        result: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError(f"JSON object keys must be str, got {type(key).__name__}")
            result[key] = _to_jsonable(item)
        return result
    if type(value) in (list, tuple):
        return [_to_jsonable(item) for item in value]
    raise TypeError(f"value is not JSON-serializable: {type(value).__name__}")


@dataclass(frozen=True)
class LinearAncestryEdge:
    child_key: str
    parent_key: str
    kind: AncestryKind = "split"

    def __post_init__(self) -> None:
        _require_nonempty(self.child_key, "child_key")
        _require_nonempty(self.parent_key, "parent_key")
        if not isinstance(self.kind, str):
            raise TypeError(f"kind must be a str, got {type(self.kind).__name__}")
        if self.kind not in _ANCESTRY_KINDS:
            raise ValueError(f"kind must be one of {sorted(_ANCESTRY_KINDS)}, got {self.kind!r}")


@dataclass(frozen=True)
class LinearIssueSnapshot:
    repo: str
    issue_id: str
    identifier: str
    title: str
    description: str
    updated_at: str
    project_id: str | None = None
    team_id: str | None = None
    team_key: str | None = None
    assignee_id: str | None = None
    labels: tuple[str, ...] = ()
    state_name: str = ""
    state_type: str = ""
    url: str = ""
    blocked_by: tuple[str, ...] = ()
    target_branch: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _freeze_tuple(self.labels, "labels"))
        object.__setattr__(self, "blocked_by", _freeze_tuple(self.blocked_by, "blocked_by"))


@dataclass(frozen=True)
class LinearPlanSnapshot:
    comment_id: str
    plan_text: str
    author: str
    created_at: str
    edited_at: str | None = None
    plan_url: str = ""
    source_updated_at: str | None = None
    source_description_sha256: str | None = None
    source_intent_revision: str | None = None


@dataclass(frozen=True)
class LinearSplitTarget:
    factory: FactoryConfig
    project: Project
    target_child_state: str | None = None
    target_child_state_type: str | None = None
    ancestry: Mapping[str, tuple[LinearAncestryEdge, ...]] = MappingProxyType({})
    initiative: Initiative | None = None
    deferrals: tuple[Deferral, ...] = ()
    expected_source_updated_at: str | None = None
    expected_source_revision: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "ancestry", _freeze_ancestry(self.ancestry))
        object.__setattr__(self, "deferrals", _freeze_items(self.deferrals, "deferrals", Deferral))


@dataclass(frozen=True)
class NativeBlockerEdge:
    blocker_part_id: str | None
    blocker_issue_key: str | None
    blocked_part_id: str
    relation_type: Literal["blocks"] = "blocks"

    def __post_init__(self) -> None:
        _require_nonempty(self.blocked_part_id, "blocked_part_id")
        if not isinstance(self.relation_type, str):
            raise TypeError(f"relation_type must be a str, got {type(self.relation_type).__name__}")
        if self.relation_type != "blocks":
            raise ValueError(f"relation_type must be 'blocks', got {self.relation_type!r}")
        _optional_nonempty(self.blocker_part_id, "blocker_part_id")
        _optional_nonempty(self.blocker_issue_key, "blocker_issue_key")
        if (self.blocker_part_id is None) == (self.blocker_issue_key is None):
            raise ValueError("exactly one of blocker_part_id or blocker_issue_key must be set")


@dataclass(frozen=True)
class LinearChildSpec:
    order: int
    part_id: str
    source_part_index: int
    title: str
    body: str
    risk: Risk
    estimate: int
    project_id: str | None
    team_id: str | None
    assignee_id: str | None
    target_branch: str | None
    labels: tuple[str, ...] = ()
    touches: tuple[str, ...] = ()
    out_of_scope: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    design_refs: tuple[str, ...] = ()
    journeys: tuple[Journey, ...] = ()
    claims: tuple[Claim, ...] = ()
    requirement_ids: tuple[str, ...] = ()
    proofs: tuple[str, ...] = ()
    blocked_by_parts: tuple[str, ...] = ()
    external_blockers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_int(self.order, "order", minimum=1)
        _require_nonempty(self.part_id, "part_id")
        _require_int(self.source_part_index, "source_part_index", minimum=1)
        _require_nonempty(self.title, "title")
        _require_str(self.body, "body")
        if _require_str(self.risk, "risk") not in _RISKS:
            raise ValueError(f"risk must be one of {sorted(_RISKS)}, got {self.risk!r}")
        _require_int(self.estimate, "estimate")
        for name in ("project_id", "team_id", "assignee_id", "target_branch"):
            _optional_nonempty(getattr(self, name), name)
        for name in (
            "labels",
            "touches",
            "out_of_scope",
            "requires",
            "design_refs",
            "requirement_ids",
            "proofs",
            "blocked_by_parts",
            "external_blockers",
        ):
            object.__setattr__(self, name, _freeze_items(getattr(self, name), name, str))
        object.__setattr__(self, "journeys", _freeze_tuple(self.journeys, "journeys"))
        object.__setattr__(self, "claims", _freeze_items(self.claims, "claims", Claim))


@dataclass(frozen=True)
class ParentConstraints:
    """What every child inherits from the source issue and target, before its own part overrides anything."""

    project_id: str | None
    team_id: str | None
    assignee_id: str | None
    target_branch: str | None
    risk: Risk
    labels: tuple[str, ...] = ()
    out_of_scope: tuple[str, ...] = ()
    touches: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    design_refs: tuple[str, ...] = ()
    journeys: tuple[Journey, ...] = ()
    goal: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("project_id", "team_id", "assignee_id", "target_branch"):
            _optional_nonempty(getattr(self, name), name)
        if _require_str(self.risk, "risk") not in _RISKS:
            raise ValueError(f"risk must be one of {sorted(_RISKS)}, got {self.risk!r}")
        for name in ("labels", "out_of_scope", "touches", "requires", "design_refs", "goal"):
            object.__setattr__(self, name, _freeze_items(getattr(self, name), name, str))
        object.__setattr__(self, "journeys", _freeze_tuple(self.journeys, "journeys"))


@dataclass(frozen=True)
class RawSplitPart:
    """One child of a plan's proposed split as written, before ordering or inheriting from the parent.

    `None` for `risk`, `goal`, `touches` or `design_refs` means the part has no such value; `()` means it names none.
    `touches_text` is the `Touches:` lines as written, with the wildcards that `touches` drops.
    """

    source_part_index: int
    title: str
    criteria: tuple[str, ...]
    estimate: int
    depends_on_parts: tuple[int, ...] = ()
    external_blockers: tuple[str, ...] = ()
    risk: Risk | None = None
    goal: str | None = None
    scope: str = ""
    touches: tuple[str, ...] | None = None
    requires: tuple[str, ...] = ()
    design_refs: tuple[str, ...] | None = None
    touches_text: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        _require_int(self.source_part_index, "source_part_index", minimum=1)
        _require_nonempty(self.title, "title")
        _require_str(self.touches_text, "touches_text")
        object.__setattr__(self, "criteria", _freeze_items(self.criteria, "criteria", str))
        if not self.criteria:
            raise ValueError("criteria must not be empty")
        for criterion in self.criteria:
            _require_nonempty(criterion, "criteria")
        _require_int(self.estimate, "estimate")
        object.__setattr__(self, "depends_on_parts", _freeze_tuple(self.depends_on_parts, "depends_on_parts"))
        for index in self.depends_on_parts:
            if _require_int(index, "depends_on_parts", minimum=1) == self.source_part_index:
                raise ValueError(f"part {index} must not depend on itself")
        object.__setattr__(self, "external_blockers", _freeze_tuple(self.external_blockers, "external_blockers"))
        for key in self.external_blockers:
            _require_match(key, "external_blockers", _LINEAR_KEY)
        if self.risk is not None and _require_str(self.risk, "risk") not in _RISKS:
            raise ValueError(f"risk must be one of {sorted(_RISKS)} or None, got {self.risk!r}")
        _optional_nonempty(self.goal, "goal")
        _require_str(self.scope, "scope")
        object.__setattr__(self, "requires", _freeze_items(self.requires, "requires", str))
        for name in ("touches", "design_refs"):
            if getattr(self, name) is not None:
                object.__setattr__(self, name, _freeze_items(getattr(self, name), name, str))


@dataclass(frozen=True)
class OrderedSplitPart:
    order: int
    part_id: str
    part: RawSplitPart
    blocked_by_parts: tuple[str, ...] = ()
    external_blockers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_int(self.order, "order", minimum=1)
        expected_id = f"part-{self.order}"
        if _require_str(self.part_id, "part_id") != expected_id:
            raise ValueError(f"part_id must be {expected_id!r}, got {self.part_id!r}")
        if not isinstance(self.part, RawSplitPart):
            raise TypeError(f"part must be a RawSplitPart, got {type(self.part).__name__}")
        object.__setattr__(self, "blocked_by_parts", _freeze_items(self.blocked_by_parts, "blocked_by_parts", str))
        for blocker in self.blocked_by_parts:
            if _require_match(blocker, "blocked_by_parts", _PART_ID) == self.part_id:
                raise ValueError(f"{blocker} must not block itself")
        object.__setattr__(self, "external_blockers", _freeze_items(self.external_blockers, "external_blockers", str))
        for key in self.external_blockers:
            _require_match(key, "external_blockers", _LINEAR_KEY)


@dataclass(frozen=True)
class SourceRevisionBinding:
    repo: str
    issue_id: str
    identifier: str
    updated_at: str
    description_sha256: str
    intent_revision: str
    plan_comment_id: str
    plan_sha256: str
    estimate: int | None = None
    deletions: int | None = None

    def __post_init__(self) -> None:
        for name in (
            "repo",
            "issue_id",
            "identifier",
            "updated_at",
            "description_sha256",
            "intent_revision",
            "plan_comment_id",
            "plan_sha256",
        ):
            _require_str(getattr(self, name), name)
        if self.estimate is not None:
            _require_int(self.estimate, "estimate")
        if self.deletions is not None:
            _require_int(self.deletions, "deletions")


@dataclass(frozen=True)
class LinearSplitProposal:
    binding: SourceRevisionBinding
    children: tuple[LinearChildSpec, ...]
    blocker_edges: tuple[NativeBlockerEdge, ...]
    coverage: CoverageReport
    fingerprint: str
    over_size_summary: str
    source_split_depth: int
    child_split_depth: int
    split_max_depth: int
    schema_version: int = SCHEMA_VERSION
    decision_state: str = DECISION_STATE
    operator_decision_required: bool = True
    auto_create: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.binding, SourceRevisionBinding):
            raise TypeError(f"binding must be a SourceRevisionBinding, got {type(self.binding).__name__}")
        children = _freeze_items(self.children, "children", LinearChildSpec)
        if not children:
            raise ValueError("children must not be empty")
        object.__setattr__(self, "children", children)
        object.__setattr__(
            self,
            "blocker_edges",
            _freeze_items(self.blocker_edges, "blocker_edges", NativeBlockerEdge),
        )
        if not isinstance(self.coverage, CoverageReport):
            raise TypeError(f"coverage must be a CoverageReport, got {type(self.coverage).__name__}")
        _require_nonempty(self.fingerprint, "fingerprint")
        _require_nonempty(self.over_size_summary, "over_size_summary")
        _require_int(self.source_split_depth, "source_split_depth")
        _require_int(self.child_split_depth, "child_split_depth")
        _require_int(self.split_max_depth, "split_max_depth")
        if type(self.schema_version) is not int:
            raise TypeError(f"schema_version must be an int, got {type(self.schema_version).__name__}")
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"schema_version must be {SCHEMA_VERSION}, got {self.schema_version}")
        if _require_str(self.decision_state, "decision_state") != DECISION_STATE:
            raise ValueError(f"decision_state must be {DECISION_STATE!r}, got {self.decision_state!r}")
        if type(self.operator_decision_required) is not bool:
            raise TypeError(
                f"operator_decision_required must be a bool, got {type(self.operator_decision_required).__name__}"
            )
        if self.operator_decision_required is not True:
            raise ValueError("operator_decision_required must be True")
        if type(self.auto_create) is not bool:
            raise TypeError(f"auto_create must be a bool, got {type(self.auto_create).__name__}")
        if self.auto_create is not False:
            raise ValueError("auto_create must be False")

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["coverage"]["ok"] = self.coverage.ok
        return _to_jsonable(raw)


@dataclass(frozen=True)
class SplitDefect:
    code: str
    message: str
    part_id: str | None = None
    field: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty(self.code, "code")
        _require_nonempty(self.message, "message")
        _optional_nonempty(self.part_id, "part_id")
        _optional_nonempty(self.field, "field")


@dataclass(frozen=True)
class LinearSplitPreviewResult:
    ok: bool
    proposal: LinearSplitProposal | None
    defects: tuple[SplitDefect, ...]
    coverage: CoverageReport | None
    binding: SourceRevisionBinding
    decision_state: str = DECISION_STATE

    def __post_init__(self) -> None:
        if type(self.ok) is not bool:
            raise TypeError(f"ok must be a bool, got {type(self.ok).__name__}")
        if not isinstance(self.binding, SourceRevisionBinding):
            raise TypeError(f"binding must be a SourceRevisionBinding, got {type(self.binding).__name__}")
        if self.coverage is not None and not isinstance(self.coverage, CoverageReport):
            raise TypeError(f"coverage must be a CoverageReport or None, got {type(self.coverage).__name__}")
        if self.proposal is not None and not isinstance(self.proposal, LinearSplitProposal):
            raise TypeError(f"proposal must be a LinearSplitProposal or None, got {type(self.proposal).__name__}")
        object.__setattr__(self, "defects", _freeze_items(self.defects, "defects", SplitDefect))
        if _require_str(self.decision_state, "decision_state") != DECISION_STATE:
            raise ValueError(f"decision_state must be {DECISION_STATE!r}, got {self.decision_state!r}")
        if self.ok:
            if self.proposal is None:
                raise ValueError("proposal must be set when ok is True")
            if self.defects:
                raise ValueError("defects must be empty when ok is True")
            if self.binding != self.proposal.binding:
                raise ValueError("binding must equal proposal.binding when ok is True")
            if self.coverage != self.proposal.coverage:
                raise ValueError("coverage must equal proposal.coverage when ok is True")
            if not self.proposal.coverage.ok:
                raise ValueError("coverage must pass when ok is True")
        else:
            if self.proposal is not None:
                raise ValueError("proposal must be None when ok is False")
            if not self.defects:
                raise ValueError("defects must not be empty when ok is False")

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["proposal"] = None if self.proposal is None else self.proposal.to_dict()
        if self.coverage is not None:
            raw["coverage"]["ok"] = self.coverage.ok
        return _to_jsonable(raw)


def _pre_split_text(plan_text: str) -> str:
    lines = list(unfenced_lines(plan_text))
    bounds = split_bounds(lines)
    return "\n".join(lines if bounds is None else lines[: bounds[0]])


def source_revision_binding(
    source: LinearIssueSnapshot, plan: LinearPlanSnapshot, *, exclusions: Iterable[str] = ()
) -> SourceRevisionBinding:
    """Bind a split to the exact source description, criteria, exclusions and plan it was read from.

    The estimate and deletions are the parent plan's own, never a proposed part's.
    """
    description = _require_str(source.description, "source.description")
    plan_text = _require_str(plan.plan_text, "plan.plan_text")
    evidence = criteria_evidence(
        issue_key=source.identifier,
        issue_url=source.url or None,
        brief=None,
        issue_body=description,
        pr_body=None,
        ready_starts_review=False,
        limit=len(description),
        whole=True,
    )
    own_text = _pre_split_text(plan_text)
    return SourceRevisionBinding(
        repo=source.repo,
        issue_id=source.issue_id,
        identifier=source.identifier,
        updated_at=source.updated_at,
        description_sha256=hashlib.sha256(description.encode("utf-8")).hexdigest(),
        intent_revision=freeze(evidence, exclusions=_freeze_items(exclusions, "exclusions", str)).revision,
        plan_comment_id=plan.comment_id,
        plan_sha256=hashlib.sha256(plan_text.encode("utf-8")).hexdigest(),
        estimate=plan_estimate(own_text),
        deletions=plan_deletions(own_text),
    )


def over_size_summary(
    binding: SourceRevisionBinding, criteria_count: int, factory: FactoryConfig
) -> tuple[str | None, tuple[SplitDefect, ...]]:
    """Return the dispatcher's size reason for an oversized plan, or None and why there is none."""
    _require_int(criteria_count, "criteria_count")
    estimate = binding.estimate
    if estimate is None:
        message = "the plan has no whole-number `Estimate:` line before `## Proposed split`"
        return None, (SplitDefect("missing-estimate", message, field="estimate"),)
    effective = effective_estimate(estimate, binding.deletions)
    padded = padded_estimate(effective, factory.plan_padding_factor)
    weighed = f" deletions={binding.deletions} effective={effective}" if effective != estimate else ""
    reason = (
        f"estimate={estimate}{weighed} x{padding_text(factory.plan_padding_factor)}={padded} "
        f"(line {factory.plan_max_lines}), criteria={criteria_count} (line {factory.plan_max_criteria})"
    )
    if padded > factory.plan_max_lines or criteria_count > factory.plan_max_criteria:
        return reason, ()
    return None, (SplitDefect("not-oversized", f"the plan fits: {reason}", field="estimate"),)


def _extract_restrictions(lines: Iterable[str]) -> tuple[list[re.Match[str]], list[str]]:
    found: list[re.Match[str]] = []
    rest: list[str] = []
    for line in lines:
        match = _SPLIT_RESTRICTION.match(line)
        if match:
            found.append(match)
        rest.append("" if match else line)
    return found, rest


def _restriction_values(found: Iterable[re.Match[str]], name: str, group: str = "value") -> list[str]:
    return [match[group] for match in found if " ".join(match["name"].lower().split()) == name]


def _restriction_text(found: Iterable[re.Match[str]], name: str) -> str:
    return "\n".join(f"{name}:{value}" for value in _restriction_values(found, name))


def _restriction_gates(found: Iterable[re.Match[str]], name: str) -> GateLines:
    return parse_gate_lines(_restriction_text(found, name), "")


def _parse_depends(
    lines: Iterable[str], number: int, count: int
) -> tuple[tuple[int, ...], tuple[str, ...], list[tuple[str, str]]]:
    declared = [match.group(1).strip() for line in lines if (match := _SPLIT_DEPENDS.match(line))]
    values = [value.removesuffix(".").rstrip() for value in declared]
    if not values:
        return (), (), [("missing-depends-on", "has no `Depends on:` line")]
    if len(values) > 1:
        return (), (), [("malformed-depends-on", f"has {len(values)} `Depends on:` lines")]
    if values[0].lower() == "none":
        return (), (), []
    known = {str(index): index for index in range(1, count + 1)}
    parts: set[int] = set()
    keys: set[str] = set()
    problems: list[tuple[str, str]] = []
    for token in _DEPENDS_SEPARATOR.split(values[0]):
        if ref := _PART_REF.fullmatch(token):
            index = known.get(ref.group(1))
            if index is None:
                problems.append(("unknown-part-ref", f"depends on {token!r}, but the split has parts 1 to {count}"))
            elif index == number:
                problems.append(("self-dependency", "depends on itself"))
            else:
                parts.add(index)
        elif _LINEAR_KEY.fullmatch(token):
            keys.add(token)
        elif github_refs(token, ""):
            problems.append(("github-blocker-ref", f"depends on GitHub ref {token!r}; name a part or a Linear key"))
        else:
            problems.append(("malformed-depends-on", f"has an unreadable `Depends on:` entry {token!r}"))
    return tuple(sorted(parts)), tuple(sorted(keys)), problems


def parse_linear_split_parts(plan_text: str) -> tuple[tuple[RawSplitPart, ...], tuple[SplitDefect, ...]]:
    """Return the parts of the plan's proposed split in source order, or no parts and every defect found."""
    lines = list(unfenced_lines(_require_str(plan_text, "plan_text")))
    bounds = split_bounds(lines)
    if bounds is None:
        return (), (SplitDefect("no-proposed-split", "the plan has no unfenced `## Proposed split` section"),)
    section = lines[bounds[0] : bounds[1]]
    child_level = len(section[0].split()[0]) + 1
    blocks: list[tuple[str, list[str]]] = []
    for line in section[1:]:
        heading = HEADING.match(f"{line.strip()} ")
        if heading and len(heading.group(1)) == child_level:
            blocks.append((heading.group(2), []))
        elif blocks:
            blocks[-1][1].append(line)

    parts: list[RawSplitPart] = []
    defects: list[SplitDefect] = []
    if len(blocks) < 2:
        defects.append(SplitDefect("too-few-parts", f"the proposed split has {len(blocks)} parts; it needs at least 2"))
    for number, (title, block) in enumerate(blocks, 1):
        restrictions, block = _extract_restrictions(block)
        indented = [line.strip() for line in block if line[:1].isspace()]
        scope, block = split_scope(block)
        criteria, block = split_criteria(block)
        prose = "\n".join((scope, *criteria))
        restrictions += _extract_restrictions(line for line in indented if line not in prose)[0]
        risks = map(_RISK_WORD.match, _restriction_values(restrictions, "risk"))
        touches = _restriction_gates(restrictions, "touches").touches
        estimate = plan_estimate("\n".join(block))
        depends_on_parts, external_blockers, depends_problems = _parse_depends(block, number, len(blocks))
        problems: list[tuple[str, str, str]] = []
        if not title:
            problems.append(("missing-title", "title", "has no title"))
        if not criteria:
            problems.append(("missing-criteria", "criteria", "has no `ac-<n>:` criteria"))
        elif bad := [criterion for criterion in criteria if not _SPLIT_CRITERION.match(criterion)]:
            problems.append(("missing-criteria", "criteria", f"has criteria without a number or text: {bad}"))
        if estimate is None:
            problems.append(("missing-estimate", "estimate", "has no whole-number `Estimate:` line"))
        problems += [(code, "depends_on", problem) for code, problem in depends_problems]
        if problems or estimate is None:
            label = f"part {number} ({title!r})" if title else f"part {number}"
            defects += [SplitDefect(code, f"{label} {problem}", field=field) for code, field, problem in problems]
            continue
        parts.append(
            RawSplitPart(
                source_part_index=number,
                title=title,
                criteria=criteria,
                estimate=estimate,
                depends_on_parts=depends_on_parts,
                external_blockers=external_blockers,
                risk=next((risk[1].lower() for risk in risks if risk), None),
                goal=split_goal(block),
                scope=scope,
                touches=tuple(sorted(touches)) if _restriction_values(restrictions, "touches") else None,
                requires=tuple(sorted(_restriction_gates(restrictions, "requires").requires)),
                design_refs=split_design_ref_field(_restriction_values(restrictions, "design ref", "field")),
                touches_text=_restriction_text(restrictions, "touches"),
            )
        )
    return ((), tuple(defects)) if defects else (tuple(parts), ())


def _canonical_part_key(part: RawSplitPart) -> tuple[str, str]:
    content = asdict(part)
    content.pop("source_part_index")
    content.pop("depends_on_parts")
    content.pop("touches_text")
    content["external_blockers"] = sorted(set(part.external_blockers))
    content["requires"] = sorted(set(part.requires))
    if part.touches is not None:
        content["touches"] = sorted(set(part.touches))
    serialized = json.dumps(_to_jsonable(content), sort_keys=True, separators=(",", ":"))
    return (part.title.casefold(), serialized)


def _join_part_numbers(numbers: Sequence[int]) -> str:
    items = [str(number) for number in numbers]
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _refine_part_colors(
    nodes: Sequence[int],
    content_keys: Mapping[int, tuple[str, str]],
    deps: Mapping[int, set[int]],
    dependents: Mapping[int, list[int]],
    order_by_index: Mapping[int, int],
) -> dict[int, int]:
    raw = {index: (content_keys[index], order_by_index.get(index, 0)) for index in nodes}
    palette = sorted(set(raw.values()))
    rank = {value: color for color, value in enumerate(palette)}
    colors = {index: rank[value] for index, value in raw.items()}
    while True:
        next_raw = {
            index: (
                colors[index],
                tuple(sorted(colors[dep] for dep in deps[index])),
                tuple(sorted(colors[dep] for dep in dependents[index])),
            )
            for index in nodes
        }
        next_palette = sorted(set(next_raw.values()))
        if len(next_palette) == len(palette):
            return colors
        palette = next_palette
        rank = {value: color for color, value in enumerate(palette)}
        colors = {index: rank[value] for index, value in next_raw.items()}


_StepCode = tuple[str, str, tuple[int, ...]]


def _next_ready_groups(
    ready: set[int],
    nodes: Sequence[int],
    content_keys: Mapping[int, tuple[str, str]],
    deps: Mapping[int, set[int]],
    dependents: Mapping[int, list[int]],
    order_by_index: Mapping[int, int],
) -> tuple[_StepCode, list[list[int]]]:
    base_keys: dict[int, _StepCode] = {
        index: (*content_keys[index], tuple(sorted(order_by_index[dep] for dep in deps[index])))
        for index in ready
    }
    best_base = min(base_keys.values())
    tied = [index for index, key in base_keys.items() if key == best_base]
    if len(tied) == 1:
        return best_base, [tied]

    colors = _refine_part_colors(nodes, content_keys, deps, dependents, order_by_index)
    best_color = min(colors[index] for index in tied)
    tied = [index for index in tied if colors[index] == best_color]
    if len(tied) == 1:
        return best_base, [tied]

    twin_groups: dict[tuple[frozenset[int], frozenset[int]], list[int]] = {}
    for index in tied:
        neighborhood = (frozenset(deps[index]), frozenset(dependents[index]))
        twin_groups.setdefault(neighborhood, []).append(index)
    if len(twin_groups) == 1:
        return best_base, [tied]

    next_order = len(order_by_index) + 1
    best_signature: tuple[tuple[int, tuple[str, str], int, tuple[int, ...], tuple[int, ...]], ...] | None = None
    winning_groups: list[list[int]] = []
    for group in twin_groups.values():
        tentative = {**order_by_index, min(group): next_order}
        refined = _refine_part_colors(nodes, content_keys, deps, dependents, tentative)
        signature = tuple(
            sorted(
                (
                    refined[index],
                    content_keys[index],
                    tentative.get(index, 0),
                    tuple(sorted(refined[dep] for dep in deps[index])),
                    tuple(sorted(refined[dep] for dep in dependents[index])),
                )
                for index in nodes
            )
        )
        if best_signature is None or signature < best_signature:
            best_signature = signature
            winning_groups = [group]
        elif signature == best_signature:
            winning_groups.append(group)
    return best_base, winning_groups


def _canonical_topological_order(
    nodes: Sequence[int],
    content_keys: Mapping[int, tuple[str, str]],
    deps: Mapping[int, set[int]],
    dependents: Mapping[int, list[int]],
) -> list[int]:
    total = len(nodes)
    best_code: list[_StepCode] | None = None
    best_order: list[int] | None = None
    automorphisms: list[dict[int, int]] = []

    def advance(
        current: int,
        step_code: _StepCode,
        ordered: list[int],
        code: list[_StepCode],
        order_by_index: dict[int, int],
        in_degree: dict[int, int],
        ready: set[int],
    ) -> None:
        ready.remove(current)
        ordered.append(current)
        code.append(step_code)
        order_by_index[current] = len(ordered)
        for dependent in dependents[current]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                ready.add(dependent)

    def search(
        ordered: list[int],
        code: list[_StepCode],
        order_by_index: dict[int, int],
        in_degree: dict[int, int],
        ready: set[int],
    ) -> int | None:
        nonlocal best_code, best_order
        if best_code is None:
            strictly_better = True
        else:
            prefix_best = best_code[: len(code)]
            if code > prefix_best:
                return None
            strictly_better = code < prefix_best

        while ready:
            step_code, groups = _next_ready_groups(
                ready, nodes, content_keys, deps, dependents, order_by_index
            )
            pos = len(code)
            if not strictly_better and best_code is not None:
                if step_code > best_code[pos]:
                    return None
                if step_code < best_code[pos]:
                    strictly_better = True

            if len(groups) == 1:
                advance(min(groups[0]), step_code, ordered, code, order_by_index, in_degree, ready)
                continue

            group_of = {node: gid for gid, group in enumerate(groups) for node in group}
            parent = list(range(len(groups)))

            def find(gid: int) -> int:
                while parent[gid] != gid:
                    parent[gid] = parent[parent[gid]]
                    gid = parent[gid]
                return gid

            applied = 0
            searched: list[int] = []
            for gid, group in enumerate(groups):
                while applied < len(automorphisms):
                    sigma = automorphisms[applied]
                    applied += 1
                    if all(sigma[node] == node for node in ordered):
                        for node, src_gid in group_of.items():
                            dst_gid = group_of.get(sigma[node])
                            if dst_gid is not None:
                                r1, r2 = find(src_gid), find(dst_gid)
                                if r1 != r2:
                                    parent[r2] = r1
                root = find(gid)
                if any(find(done) == root for done in searched):
                    continue

                child_ordered = list(ordered)
                child_code = list(code)
                child_order_by_index = dict(order_by_index)
                child_in_degree = dict(in_degree)
                child_ready = set(ready)
                advance(
                    min(group),
                    step_code,
                    child_ordered,
                    child_code,
                    child_order_by_index,
                    child_in_degree,
                    child_ready,
                )
                jump = search(
                    child_ordered,
                    child_code,
                    child_order_by_index,
                    child_in_degree,
                    child_ready,
                )
                searched.append(gid)
                if jump is not None and jump < pos:
                    return jump
            return None

        if best_code is None or best_order is None or strictly_better:
            best_code = list(code)
            best_order = list(ordered)
            return None

        lca = next(i for i in range(total) if ordered[i] != best_order[i])
        automorphisms.append({best_order[i]: ordered[i] for i in range(total)})
        return lca

    initial_in_degree = {index: len(deps[index]) for index in nodes}
    initial_ready = {index for index, degree in initial_in_degree.items() if degree == 0}
    search([], [], {}, initial_in_degree, initial_ready)
    return [] if best_order is None else best_order


def order_linear_split_parts(
    parts: Iterable[RawSplitPart],
    external_blockers: Iterable[str] = (),
) -> tuple[tuple[OrderedSplitPart, ...], tuple[NativeBlockerEdge, ...], tuple[SplitDefect, ...]]:
    """Topologically order raw split parts deterministically and build their native blocker edges."""
    raw_parts = _freeze_items(parts, "parts", RawSplitPart)
    by_index: dict[int, RawSplitPart] = {}
    for part in raw_parts:
        if part.source_part_index in by_index:
            raise ValueError(f"duplicate source_part_index: {part.source_part_index}")
        by_index[part.source_part_index] = part

    deps: dict[int, set[int]] = {}
    dependents: dict[int, list[int]] = {index: [] for index in by_index}
    for index, part in by_index.items():
        part_deps: set[int] = set()
        for dep in part.depends_on_parts:
            if dep not in by_index:
                raise ValueError(f"part {index} depends on unknown part index {dep}")
            part_deps.add(dep)
        deps[index] = part_deps
        for dep in part_deps:
            dependents[dep].append(index)

    inherited = _freeze_items(external_blockers, "external_blockers", str)
    bad_inherited = sorted({key for key in inherited if not _LINEAR_KEY.fullmatch(key)})
    defects: list[SplitDefect] = [
        SplitDefect(
            "invalid-external-blocker",
            f"inherited external blocker {key!r} is not a valid Linear issue key",
            field="external_blockers",
        )
        for key in bad_inherited
    ]

    in_degree = {index: len(part_deps) for index, part_deps in deps.items()}
    ready = [index for index, degree in in_degree.items() if degree == 0]
    visited = 0
    while ready:
        current = ready.pop()
        visited += 1
        for dependent in dependents[current]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                ready.append(dependent)

    if visited < len(by_index):
        cycle_parts = {index for index, degree in in_degree.items() if degree > 0}
        while True:
            pruned = {
                index
                for index in cycle_parts
                if any(dependent in cycle_parts for dependent in dependents[index])
            }
            if pruned == cycle_parts:
                break
            cycle_parts = pruned
        defects.append(
            SplitDefect(
                "dependency-cycle",
                f"parts {_join_part_numbers(sorted(cycle_parts))} form a dependency cycle",
                field="depends_on",
            )
        )

    if defects:
        return (), (), tuple(defects)

    nodes = tuple(by_index)
    content_keys = {index: _canonical_part_key(part) for index, part in by_index.items()}
    ordered_indices = _canonical_topological_order(nodes, content_keys, deps, dependents)
    order_by_index = {index: order for order, index in enumerate(ordered_indices, 1)}

    part_id_by_index = {index: f"part-{order}" for index, order in order_by_index.items()}
    inherited_set = set(inherited)
    ordered_parts: list[OrderedSplitPart] = []
    edges: list[NativeBlockerEdge] = []
    for index in ordered_indices:
        order = order_by_index[index]
        part_id = part_id_by_index[index]
        part = by_index[index]
        dep_indices = sorted(deps[index], key=order_by_index.__getitem__)
        blocked_by_parts = tuple(part_id_by_index[dep] for dep in dep_indices)
        merged_external = tuple(sorted(inherited_set | set(part.external_blockers)))
        ordered_parts.append(
            OrderedSplitPart(
                order=order,
                part_id=part_id,
                part=part,
                blocked_by_parts=blocked_by_parts,
                external_blockers=merged_external,
            )
        )
        for dep_id in blocked_by_parts:
            edges.append(NativeBlockerEdge(dep_id, None, part_id))
        for key in merged_external:
            edges.append(NativeBlockerEdge(None, key, part_id))
    return tuple(ordered_parts), tuple(edges), ()


def _journey_fields(journey: Journey) -> tuple[str, bool]:
    journey_id, new = getattr(journey, "id", None), getattr(journey, "new", None)
    if not isinstance(journey_id, str) or type(new) is not bool:
        raise TypeError(f"journeys items must be Journey, got {type(journey).__name__}")
    return journey_id, new


def _journey_token(journey: Journey) -> str:
    journey_id, new = _journey_fields(journey)
    return f"new:{journey_id}" if new else journey_id


def _touches_token(path: str) -> str:
    # The parser strips punctuation, a leading `./` and one `:line` suffix, so a parsed path may need them back.
    for token in (path, f"./{path}", f"{path}:1", f"./{path}:1"):
        if parse_gate_lines(f"Touches: {token}", "").touches == {path}:
            return token
    return path


def render_linear_child_body(
    child: LinearChildSpec,
    *,
    source_key: str,
    goal: str,
    criteria: Sequence[str],
    scope: str = "",
    plan_url: str = "",
) -> str:
    if not isinstance(child, LinearChildSpec):
        raise TypeError(f"child must be a LinearChildSpec, got {type(child).__name__}")
    _require_match(source_key, "source_key", _LINEAR_KEY)
    goal_text = "\n".join(_require_nonempty(goal, "goal").strip().splitlines())
    scope_lines = _require_str(scope, "scope").strip().splitlines()
    plan = f" (plan {_require_line(plan_url, 'plan_url')})" if _require_str(plan_url, "plan_url") else ""
    criteria = _freeze_items(criteria, "criteria", str)
    if not criteria:
        raise ValueError("criteria must not be empty")
    for name, items in (("criteria", criteria), ("out_of_scope", child.out_of_scope), ("requires", child.requires)):
        for item in items:
            _require_line(item, name)
    parts = {_require_match(part, "blocked_by_parts", _PART_ID) for part in child.blocked_by_parts}
    keys = {_require_match(key, "external_blockers", _LINEAR_KEY) for key in child.external_blockers}
    # A path with a stray `(` goes last, or the parser drops everything up to a later `)`.
    touches = sorted(set(child.touches), key=lambda path: ("(" in path, path))
    blockers = (*sorted(parts, key=lambda part: (len(part), part)), *sorted(keys))
    journeys = tuple(dict.fromkeys(map(_journey_token, child.journeys)))
    design_refs = tuple(dict.fromkeys(child.design_refs))

    header = [
        f"Risk: {child.risk}",
        "Plan first: no",
        f"Depends on: {', '.join(blockers) or 'none'}",
        "Conflicts with: none",
    ]
    if child.target_branch is not None:
        header.append(f"Target branch: {child.target_branch}")
    for label, values in (
        ("Touches", tuple(map(_touches_token, touches))),
        ("Requires", sorted(set(child.requires))),
        ("Features", journeys),
        ("Design ref", design_refs),
    ):
        if values:
            header.append(f"{label}: {', '.join(values)}")
    blocks = [f"Split from {source_key}{plan}.", "\n".join(header), "## Goal", goal_text]
    if scope_lines:
        blocks += ["## Scope", "\n".join(f"> {line}".rstrip() for line in scope_lines)]
    if child.out_of_scope:
        blocks += ["## Out of scope", "\n".join(f"- {item}" for item in child.out_of_scope)]
    blocks += ["## Acceptance criteria", "\n".join(f"- {item}" for item in criteria), f"Estimate: {child.estimate}"]
    body = "\n\n".join(blocks) + "\n"

    if len(body) > BODY_LIMIT:
        raise ValueError(f"body is {len(body)} characters, over BODY_LIMIT {BODY_LIMIT}")
    gates = parse_gate_lines(body, "")
    if gates.blocked_by or gates.conflicts_with:
        raise ValueError("body names GitHub blockers; Linear blockers are native relations")
    if gates.touches != frozenset(child.touches):
        raise ValueError(f"body Touches {sorted(gates.touches)} differ from the spec's {sorted(set(child.touches))}")
    if extra := gates.requires - {item.lower() for item in child.requires}:
        raise ValueError(f"body Requires names {sorted(extra)}, which the spec does not")
    intake = parse_intake(body, ())
    if intake.defects:
        raise ValueError("; ".join(f"{defect.code}: {defect.reason}" for defect in intake.defects))
    for name, parsed, expected in (
        ("ticket_type", intake.ticket_type, None),
        ("target_branch", intake.target_branch, child.target_branch),
        ("journeys", tuple(map(_journey_token, intake.journeys)), journeys),
        ("design_refs", intake.design_refs, design_refs),
        ("criteria count", len(intake.criteria) + len(intake.ops_criteria), len(criteria)),
        ("out_of_scope count", len(intake.out_of_scope), len(child.out_of_scope)),
    ):
        if parsed != expected:
            raise ValueError(f"body {name} parses as {parsed!r}, expected {expected!r}")
    return body


def _backticks(text: str, minimum: int) -> str:
    return "`" * max(minimum, 1 + max(map(len, re.findall("`+", text)), default=0))


def _text(value: str) -> str:
    return _MARKDOWN_ACTIVE.sub(r"\\\g<0>", " ".join(value.split()))


def _code(value: str) -> str:
    value = re.sub(r"[\r\n]+", " ", value)
    ticks = _backticks(value, 1)
    # CommonMark strips one space from each end, and a backtick there would join the delimiter.
    pad = " " if not value or value[0] in "` " or value[-1] in "` " else ""
    return f"{ticks}{pad}{value}{pad}{ticks}"


def _code_or_none(value: str | None) -> str:
    return "none" if value is None else _code(value)


def _codes(values: Iterable[str]) -> str:
    return ", ".join(map(_code, values))


def _field_lines(fields: Iterable[tuple[str, Iterable[str]]]) -> list[str]:
    return [f"- {label}: {text}" for label, values in fields if (text := _codes(values))]


def _preview_child_lines(child: LinearChildSpec) -> list[str]:
    fence = _backticks(child.body, 3)
    return [
        "",
        f"#### {child.order}. {_text(child.part_id)}: {_text(child.title)}",
        f"- Risk: {child.risk}; estimate: {child.estimate}",
        f"- Project: {_code_or_none(child.project_id)}; team: {_code_or_none(child.team_id)}; "
        f"assignee: {_code_or_none(child.assignee_id)}; target branch: {_code_or_none(child.target_branch)}",
        *_field_lines(
            (
                ("Labels", child.labels),
                ("Touches", child.touches),
                ("Out of scope", child.out_of_scope),
                ("Requires", child.requires),
                ("Design refs", child.design_refs),
                ("Journeys", map(_journey_token, child.journeys)),
                ("Requirement IDs", child.requirement_ids),
                ("Proofs", child.proofs),
                ("Blocked by parts", child.blocked_by_parts),
                ("External blockers", child.external_blockers),
            )
        ),
        "",
        f"{fence}markdown",
        child.body.removesuffix("\n"),
        fence,
    ]


def _preview_proposal_lines(proposal: LinearSplitProposal) -> list[str]:
    deferred = _codes(proposal.coverage.deferred)
    lines = [
        "## Proposal",
        f"- Fingerprint: {_code(proposal.fingerprint)}",
        f"- Over size: {_text(proposal.over_size_summary)}",
        f"- Split depth: source {proposal.source_split_depth}, children {proposal.child_split_depth}, "
        f"limit {proposal.split_max_depth}",
        f"- Coverage: passes; deferred: {deferred}" if deferred else "- Coverage: passes",
        "",
        "### Native blocker edges",
        *(
            f"- {_code_or_none(edge.blocker_part_id or edge.blocker_issue_key)} blocks {_code(edge.blocked_part_id)}"
            for edge in proposal.blocker_edges
        ),
    ]
    if not proposal.blocker_edges:
        lines.append("- none")
    lines += ["", "### Children"]
    for child in proposal.children:
        lines += _preview_child_lines(child)
    return lines


def _preview_rejection_lines(defects: Iterable[SplitDefect], coverage: CoverageReport | None) -> list[str]:
    lines = ["## Rejected", "", "### Defects"]
    for defect in defects:
        where = ", ".join(
            f"{name} {_code(value)}" for name, value in (("part", defect.part_id), ("field", defect.field)) if value
        )
        lines.append(f"- {_code(defect.code)}{f' ({where})' if where else ''}: {_text(defect.message)}")
    lines += ["", "### Coverage gaps"]
    if coverage is None:
        return [*lines, "Coverage was not checked."]
    if coverage.ok:
        lines.append("- none")
    lines += _field_lines((("Missing", coverage.missing),))
    if coverage.downgraded:
        dropped = (f"{_code(outcome)} (dropped: {_codes(proofs)})" for outcome, proofs in coverage.downgraded)
        lines.append(f"- Downgraded: {'; '.join(dropped)}")
    return [
        *lines,
        *_field_lines(
            (
                ("Unassigned", coverage.unassigned),
                ("Unknown", coverage.unknown),
                ("Invalid deferrals", coverage.invalid_deferrals),
                ("Deferred", coverage.deferred),
            )
        ),
    ]


def render_private_preview(result: LinearSplitPreviewResult) -> str:
    if not isinstance(result, LinearSplitPreviewResult):
        raise TypeError(f"result must be a LinearSplitPreviewResult, got {type(result).__name__}")
    binding = result.binding
    estimate, deletions = ("none" if count is None else count for count in (binding.estimate, binding.deletions))
    lines = [
        f"# Private Linear split preview: {_text(binding.identifier)}",
        "",
        "Private, read-only preview. Nothing was written to Linear.",
        f"Decision state: `{result.decision_state}`. Max decides; no child issue is created automatically.",
        "",
        "## Source binding",
        f"- Repo: {_text(binding.repo)}",
        f"- Issue: {_text(binding.identifier)} ({_code(binding.issue_id)}), updated {_text(binding.updated_at)}",
        f"- Description sha256: {_code(binding.description_sha256)}",
        f"- Intent revision: {_code(binding.intent_revision)}",
        f"- Plan comment: {_code(binding.plan_comment_id)}, sha256 {_code(binding.plan_sha256)}",
        f"- Plan estimate: {estimate}, deletions: {deletions}",
        "",
        *(
            _preview_rejection_lines(result.defects, result.coverage)
            if result.proposal is None
            else _preview_proposal_lines(result.proposal)
        ),
    ]
    return "\n".join(lines) + "\n"


def _checked_attr(owner: object, name: str, check: Callable[[Any, str], _T]) -> _T:
    try:
        value = getattr(owner, name)
    except AttributeError:
        raise TypeError(f"{type(owner).__name__} has no {name}") from None
    return check(value, name)


def _canonical_number(value: object, name: str) -> str:
    if type(value) not in (int, float):
        raise TypeError(f"{name} must be an int or float, got {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError:
        number = float("inf")
    if not abs(number) < float("inf"):
        raise ValueError(f"{name} must be finite")
    return repr(number or 0.0)


def _sorted_mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a Mapping, got {type(value).__name__}")
    return {key: value[key] for key in _sorted_set(value, name)}


def canonical_target_policy(target: LinearSplitTarget) -> dict[str, Any]:
    """Return the target settings a proposal depends on, as strict JSON with set-like fields sorted.

    `expected_source_*` is left out: it is what the caller expects of the source, not target policy.
    """
    if not isinstance(target, LinearSplitTarget):
        raise TypeError(f"target must be a LinearSplitTarget, got {type(target).__name__}")
    factory, project, initiative = target.factory, target.project, target.initiative
    hold, qa, intake = (
        _checked_attr(owner, name, lambda value, _: value)
        for owner, name in ((factory, "hold"), (factory, "qa"), (project, "intake"))
    )
    assignees = {} if intake is None else _checked_attr(intake, "linear_assignees", _sorted_mapping)
    branches = {} if intake is None else _checked_attr(intake, "base_branches", _sorted_mapping)
    deferrals = {
        tuple(_checked_attr(item, name, _require_str) for name in ("outcome_id", "decision", "destination"))
        for item in target.deferrals
    }
    policy = {
        "factory": {
            "tickets": _checked_attr(factory, "tickets", _require_str),
            "base_branch": _checked_attr(factory, "base_branch", _require_str),
            "project_base": _checked_attr(factory, "project_base", _optional_str),
            "plan_max_lines": _checked_attr(factory, "plan_max_lines", _require_int),
            "plan_max_criteria": _checked_attr(factory, "plan_max_criteria", _require_int),
            "plan_padding_factor": _checked_attr(factory, "plan_padding_factor", _canonical_number),
            "split_max_depth": _checked_attr(factory, "split_max_depth", _optional_int),
            "hold_paths": [] if hold is None else _checked_attr(hold, "paths", _sorted_set),
            "qa_paths": [] if qa is None else _checked_attr(qa, "paths", _sorted_set),
        },
        "project": {
            "repo": _checked_attr(project, "repo", _require_str),
            "linear_project_ids": _checked_attr(project, "linear_project_ids", _sorted_set),
            "shared_repo": _checked_attr(project, "shared_repo", _require_bool),
            "intake": {
                "linear_assignees": {key: _sorted_set(users, "linear_assignees") for key, users in assignees.items()},
                "base_branches": {key: _require_str(branch, "base_branches") for key, branch in branches.items()},
                **{
                    name: None if intake is None else _checked_attr(intake, name, _optional_str)
                    for name in ("linear_state", "natural_linear_state")
                },
            },
        },
        "target_child_state": _optional_str(target.target_child_state, "target_child_state"),
        "target_child_state_type": _optional_str(target.target_child_state_type, "target_child_state_type"),
        "ancestry": {
            key: sorted({(edge.child_key, edge.parent_key, edge.kind) for edge in edges})
            for key, edges in _sorted_mapping(target.ancestry, "ancestry").items()
        },
        "deferrals": sorted(deferrals),
        "initiative": None,
    }
    if initiative is not None:
        policy["initiative"] = {
            "id": _checked_attr(initiative, "id", _require_nonempty),
            "version": _checked_attr(initiative, "version", lambda value, name: _require_int(value, name, minimum=1)),
        }
    return _to_jsonable(policy)


def _canonical_child(child: LinearChildSpec) -> dict[str, Any]:
    claims = {
        (
            _require_str(claim.slice_id, "slice_id"),
            _require_str(claim.outcome_id, "outcome_id"),
            tuple(_sorted_set(claim.proof_ids, "proof_ids")),
            _require_str(claim.label, "label"),
        )
        for claim in child.claims
    }
    sets = ("labels", "touches", "requires", "requirement_ids", "proofs", "blocked_by_parts", "external_blockers")
    return {
        **asdict(child),
        **{name: _sorted_set(getattr(child, name), name) for name in sets},
        "journeys": [_journey_fields(journey) for journey in child.journeys],
        "claims": sorted(claims),
    }


def _canonical_coverage(coverage: CoverageReport) -> dict[str, Any]:
    downgraded = {
        (_require_str(outcome_id, "coverage.downgraded"), tuple(_sorted_set(proof_ids, "coverage.downgraded")))
        for outcome_id, proof_ids in _freeze_tuple(coverage.downgraded, "coverage.downgraded")
    }
    ids = ("missing", "unassigned", "unknown", "invalid_deferrals", "deferred")
    return {
        **{name: _sorted_set(getattr(coverage, name), f"coverage.{name}") for name in ids},
        "downgraded": sorted(downgraded),
        "ok": coverage.ok,
    }


def proposal_fingerprint(
    *,
    binding: SourceRevisionBinding,
    children: Sequence[LinearChildSpec],
    blocker_edges: Iterable[NativeBlockerEdge],
    coverage: CoverageReport,
    source_split_depth: int,
    child_split_depth: int,
    split_max_depth: int,
    target: LinearSplitTarget,
) -> str:
    """Return the SHA-256 hex digest of a proposal's content.

    Reordering or repeating a set-like value keeps the digest. Child order counts.
    Of `target`, only what `canonical_target_policy` returns counts.
    """
    if not isinstance(binding, SourceRevisionBinding):
        raise TypeError(f"binding must be a SourceRevisionBinding, got {type(binding).__name__}")
    children = _freeze_items(children, "children", LinearChildSpec)
    if not children:
        raise ValueError("children must not be empty")
    if not isinstance(coverage, CoverageReport):
        raise TypeError(f"coverage must be a CoverageReport, got {type(coverage).__name__}")
    edges = {
        (edge.blocker_part_id, edge.blocker_issue_key, edge.blocked_part_id, edge.relation_type)
        for edge in _freeze_items(blocker_edges, "blocker_edges", NativeBlockerEdge)
    }
    payload = {
        "schema_version": SCHEMA_VERSION,
        "decision_state": DECISION_STATE,
        "binding": asdict(binding),
        "depths": {
            "source_split_depth": _require_int(source_split_depth, "source_split_depth"),
            "child_split_depth": _require_int(child_split_depth, "child_split_depth"),
            "split_max_depth": _require_int(split_max_depth, "split_max_depth"),
        },
        "target_policy": canonical_target_policy(target),
        "children": [_canonical_child(child) for child in children],
        "blocker_edges": sorted(edges, key=lambda edge: [(value is None, value or "") for value in edge]),
        "coverage": _canonical_coverage(coverage),
    }
    serialized = json.dumps(_to_jsonable(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("ascii")).hexdigest()


def split_depths(
    source_key: str, target: LinearSplitTarget
) -> tuple[tuple[int, int, int] | None, tuple[SplitDefect, ...]]:
    """Return the source's split depth, its children's and the limit, or None and an `ancestry-cycle` defect.

    A depth is the most split edges on any one path up. Follow-up edges are walked but not counted.
    """
    if not isinstance(target, LinearSplitTarget):
        raise TypeError(f"target must be a LinearSplitTarget, got {type(target).__name__}")
    _require_nonempty(source_key, "source_key")
    configured = _checked_attr(target.factory, "split_max_depth", _optional_int)
    limit = RECOMMENDED_MAX_DEPTH if configured is None else configured

    edges: dict[str, tuple[LinearAncestryEdge, ...]] = {}
    stack = [source_key]
    while stack:
        key = stack.pop()
        if key not in edges:
            edges[key] = target.ancestry.get(key, ())
            stack.extend(edge.parent_key for edge in edges[key])

    parents = {key: sorted({edge.parent_key for edge in edges[key]}) for key in sorted(edges)}
    depths: dict[str, int] = {}
    try:
        for key in TopologicalSorter(parents).static_order():
            depths[key] = max((depths[edge.parent_key] + (edge.kind == "split") for edge in edges[key]), default=0)
    except CycleError as error:
        cycle = " -> ".join(reversed(error.args[1]))
        return None, (SplitDefect("ancestry-cycle", f"ancestry has a cycle, child to parent: {cycle}", field="ancestry"),)
    source_depth = depths[source_key]
    return (source_depth, source_depth + 1, limit), ()


def parent_constraints(source: LinearIssueSnapshot, target: LinearSplitTarget) -> ParentConstraints:
    """Read what every child inherits. An unstated risk is `high`; an unstated target branch is None."""
    if not isinstance(source, LinearIssueSnapshot):
        raise TypeError(f"source must be a LinearIssueSnapshot, got {type(source).__name__}")
    if not isinstance(target, LinearSplitTarget):
        raise TypeError(f"target must be a LinearSplitTarget, got {type(target).__name__}")
    intake = parse_intake(source.description, source.labels)
    gates = parse_gate_lines(source.description, "")
    project_intake = target.project.intake
    base_branches = {} if project_intake is None else project_intake.base_branches
    exclusions = () if target.initiative is None else target.initiative.exclusions
    labels: dict[str, str] = {}
    for label in sorted(source.labels):
        labels.setdefault(label.casefold(), label)
    return ParentConstraints(
        project_id=source.project_id,
        team_id=source.team_id,
        assignee_id=source.assignee_id,
        target_branch=source.target_branch or intake.target_branch or base_branches.get(source.project_id),
        risk="low" if intake.risk == "low" else "high",
        labels=tuple(labels[key] for key in sorted(labels)),
        out_of_scope=tuple(dict.fromkeys((*intake.out_of_scope, *(item.text for item in exclusions)))),
        touches=tuple(sorted(gates.touches)),
        requires=tuple(sorted(gates.requires)),
        design_refs=approved_design_refs(intake.design_refs),
        journeys=intake.journeys,
        goal=intake.goal,
    )


_LOW_RISK_ROOTS = ("tests", "docs")


def _low_risk_path(path: str, hold_paths: Collection[str]) -> bool:
    if ".." in path:
        return False
    path = posixpath.normpath(path.rstrip("."))
    if path.split("/", 1)[0] not in _LOW_RISK_ROOTS:
        return False
    wildcard = re.search(r"[*?]", path)
    if wildcard:
        path = path[: path.rindex("/", 0, wildcard.start())]
    return not matches_at_or_under(hold_paths, f"{path}/")


_GLOB_WILDCARDS = ("**/", "**", "*", "?")
_GLOB_REPEATS = frozenset({"**/", "**", "*"})
_TOUCH_WILDCARDS = frozenset({"*", "?"})
_OTHER_CHAR = ""
_MAX_CONTAINMENT_STATES = 10_000


def _glob_tokens(pattern: str) -> tuple[str, ...]:
    tokens: list[str] = []
    index = 0
    while index < len(pattern):
        token = next((wild for wild in _GLOB_WILDCARDS if pattern.startswith(wild, index)), pattern[index])
        tokens.append(token)
        index += len(token)
    return tuple(tokens)


def _pattern_globs(pattern: str) -> tuple[tuple[str, ...], ...]:
    if pattern.endswith("/"):
        directory = pattern[:-1]
        return (_glob_tokens(directory), _glob_tokens(f"{directory}/**"))
    return (_glob_tokens(pattern),)


def _skip_glob_repeats(tokens: tuple[str, ...], states: set[tuple[int, bool]]) -> set[tuple[int, bool]]:
    pending = list(states)
    while pending:
        index, in_segment = pending.pop()
        if not in_segment and index < len(tokens) and tokens[index] in _GLOB_REPEATS:
            skipped = (index + 1, False)
            if skipped not in states:
                states.add(skipped)
                pending.append(skipped)
    return states


def _step_glob_state(tokens: tuple[str, ...], state: tuple[int, bool], char: str) -> tuple[tuple[int, bool], ...]:
    index, in_segment = state
    if in_segment:
        return ((index, char != "/"),)
    if index == len(tokens):
        return ()
    token = tokens[index]
    if token == "**" or (token == "*" and char != "/"):
        return ((index, False),)
    if token == "**/" and char != "/":
        return ((index, True),)
    if (token == "?" and char != "/") or token == char:
        return ((index + 1, False),)
    return ()


def _step_glob_nfa(
    globs: tuple[tuple[str, ...], ...],
    states: frozenset[tuple[int, int, bool]],
    char: str,
) -> frozenset[tuple[int, int, bool]]:
    by_glob: dict[int, set[tuple[int, bool]]] = {}
    for glob_index, token_index, in_segment in states:
        stepped = _step_glob_state(globs[glob_index], (token_index, in_segment), char)
        if stepped:
            by_glob.setdefault(glob_index, set()).update(stepped)
    return frozenset(
        (glob_index, token_index, in_segment)
        for glob_index, glob_states in by_glob.items()
        for token_index, in_segment in _skip_glob_repeats(globs[glob_index], glob_states)
    )


def _is_valid_literal_path(path: str) -> bool:
    return (
        bool(path)
        and not path.startswith("/")
        and not path.endswith("/")
        and "//" not in path
        and not (_TOUCH_WILDCARDS & set(path))
    )


def _globs_contained(
    child_globs: tuple[tuple[str, ...], ...],
    parent_globs: tuple[tuple[str, ...], ...],
) -> bool:
    literals = {
        token
        for tokens in (*child_globs, *parent_globs)
        for token in tokens
        if token not in _GLOB_WILDCARDS
    }
    alphabet = ("/", _OTHER_CHAR, *sorted(literals - {"/"}))

    parent_start = frozenset(
        (glob_index, token_index, in_segment)
        for glob_index, tokens in enumerate(parent_globs)
        for token_index, in_segment in _skip_glob_repeats(tokens, {(0, False)})
    )
    child_starts = [
        (glob_index, token_index, in_segment)
        for glob_index, tokens in enumerate(child_globs)
        for token_index, in_segment in _skip_glob_repeats(tokens, {(0, False)})
    ]

    # path_state restricts witnesses to repo-relative paths ([^/]+(?:/[^/]+)*):
    # 0 = start, 1 = inside segment (accepting), 2 = after '/'.
    visited: set[tuple[tuple[int, int, bool], frozenset[tuple[int, int, bool]], int]] = {
        (child_state, parent_start, 0) for child_state in child_starts
    }
    if len(visited) > _MAX_CONTAINMENT_STATES:
        return False
    queue = list(visited)
    matched_valid_path = False

    while queue:
        child_state, parent_states, path_state = queue.pop()
        glob_index, token_index, in_segment = child_state
        if path_state == 1 and not in_segment and token_index == len(child_globs[glob_index]):
            matched_valid_path = True
            if not any(
                not p_in_seg and p_idx == len(parent_globs[p_glob])
                for p_glob, p_idx, p_in_seg in parent_states
            ):
                return False

        for char in alphabet:
            if char == "/":
                if path_state != 1:
                    continue
                next_path_state = 2
            else:
                next_path_state = 1

            stepped = _step_glob_state(child_globs[glob_index], (token_index, in_segment), char)
            if not stepped:
                continue
            next_child_states = _skip_glob_repeats(child_globs[glob_index], set(stepped))
            next_parent_states = _step_glob_nfa(parent_globs, parent_states, char)
            for next_idx, next_in_seg in next_child_states:
                item = ((glob_index, next_idx, next_in_seg), next_parent_states, next_path_state)
                if item not in visited:
                    if len(visited) >= _MAX_CONTAINMENT_STATES:
                        return False
                    visited.add(item)
                    queue.append(item)

    return matched_valid_path


def _globs_overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Whether some repo-relative path matches both globs."""
    pending = [
        (left, right, True)
        for left in _skip_glob_repeats(first, {(0, False)})
        for right in _skip_glob_repeats(second, {(0, False)})
    ]
    visited = set(pending)
    while pending:
        left, right, segment_start = pending.pop()
        if not segment_start and left == (len(first), False) and right == (len(second), False):
            return True
        next_tokens = {*first[left[0] : left[0] + 1], *second[right[0] : right[0] + 1]}
        for char in {"/", _OTHER_CHAR, *next_tokens}.difference(_GLOB_WILDCARDS):
            if char == "/" and segment_start:
                continue
            for next_left in _skip_glob_repeats(first, set(_step_glob_state(first, left, char))):
                for next_right in _skip_glob_repeats(second, set(_step_glob_state(second, right, char))):
                    state = (next_left, next_right, char == "/")
                    if state not in visited:
                        visited.add(state)
                        pending.append(state)
    return False


def _touches_overlap(touch: str, pattern: str) -> bool:
    path = posixpath.normpath(touch).lstrip("/") + ("/" if touch.endswith("/") else "")
    return any(_globs_overlap(first, second) for first in _pattern_globs(path) for second in _pattern_globs(pattern))


def _touch_within_parent(child: str, parent_touches: tuple[str, ...]) -> bool:
    if child in parent_touches:
        return True
    if ".." in child.split("/"):
        return False
    if _is_valid_literal_path(child):
        return path_matches(parent_touches, child)
    child_globs = _pattern_globs(child)
    if len(parent_touches) > 1 and any(
        _globs_contained(child_globs, _pattern_globs(parent)) for parent in parent_touches
    ):
        return True
    parent_globs = tuple(glob for pattern in parent_touches for glob in _pattern_globs(pattern))
    return _globs_contained(child_globs, parent_globs)


def _narrow_touches(
    part_touches: tuple[str, ...] | None, parent_touches: tuple[str, ...]
) -> tuple[tuple[str, ...], bool]:
    if part_touches is None:
        return parent_touches, True
    if not parent_touches:
        return tuple(sorted(set(part_touches))), True
    narrowed = tuple(sorted({path for path in part_touches if _touch_within_parent(path, parent_touches)}))
    return (narrowed, True) if narrowed else ((), False)


def _child_risk(
    parent_risk: Risk, part_risk: Risk | None, touches: tuple[str, ...], hold_paths: Collection[str]
) -> Risk:
    if part_risk == "high":
        return "high"
    if parent_risk == "low":
        return "low"
    if touches and all(_low_risk_path(path, hold_paths) for path in touches):
        return "low"
    return "high"


def _narrow_design_refs(part_refs: tuple[str, ...] | None, approved: tuple[str, ...]) -> tuple[str, ...]:
    if part_refs is None:
        return approved
    allowed = set(approved)
    return tuple(dict.fromkeys(ref for ref in part_refs if ref in allowed))


def _driven_journeys(criteria: tuple[str, ...], parent: tuple[Journey, ...]) -> tuple[str, ...]:
    tags = [tag for criterion in criteria if (tag := qa_tag(criterion)) is not None]
    named = dict.fromkeys(journey_id for tag in tags for journey_id in tag.journeys)
    if any(not tag.journeys for tag in tags):
        named.update(dict.fromkeys(journey.id for journey in parent))
    return tuple(named)


def build_linear_child_specs(
    source: LinearIssueSnapshot,
    plan: LinearPlanSnapshot,
    target: LinearSplitTarget,
    ordered: Sequence[OrderedSplitPart],
    constraints: ParentConstraints,
) -> tuple[tuple[LinearChildSpec, ...], tuple[SplitDefect, ...]]:
    """Build each rendered `LinearChildSpec` in `ordered` order, or no children and every defect found."""
    if not isinstance(source, LinearIssueSnapshot):
        raise TypeError(f"source must be a LinearIssueSnapshot, got {type(source).__name__}")
    if not isinstance(plan, LinearPlanSnapshot):
        raise TypeError(f"plan must be a LinearPlanSnapshot, got {type(plan).__name__}")
    if not isinstance(target, LinearSplitTarget):
        raise TypeError(f"target must be a LinearSplitTarget, got {type(target).__name__}")
    ordered_parts = _freeze_items(ordered, "ordered", OrderedSplitPart)
    if not isinstance(constraints, ParentConstraints):
        raise TypeError(f"constraints must be a ParentConstraints, got {type(constraints).__name__}")

    hold = _checked_attr(target.factory, "hold", lambda value, _: value)
    hold_paths = (
        () if hold is None else _checked_attr(hold, "paths", lambda value, name: _freeze_items(value, name, str))
    )
    approved_refs = approved_design_refs(constraints.design_refs)

    parent_journeys: dict[str, Journey] = {}
    for journey in constraints.journeys:
        journey_id, _ = _journey_fields(journey)
        parent_journeys.setdefault(journey_id, journey)

    landed_after: dict[str, frozenset[str]] = {}
    specs: list[LinearChildSpec] = []
    defects: list[SplitDefect] = []

    for ordered_part in ordered_parts:
        part_id = ordered_part.part_id
        if part_id in landed_after:
            raise ValueError(f"duplicate part_id: {part_id}")
        for blocker in ordered_part.blocked_by_parts:
            if blocker not in landed_after:
                raise ValueError(f"{part_id} depends on {blocker!r}, which is not an earlier ordered part")

        part = ordered_part.part
        touches, touches_ok = _narrow_touches(part.touches, constraints.touches)
        if not touches_ok:
            defects.append(
                SplitDefect(
                    "touches-outside-parent",
                    f"{part_id} names no paths inside the parent's `Touches:`",
                    part_id=part_id,
                    field="touches",
                )
            )

        ancestors_landed = frozenset().union(*(landed_after[blocker] for blocker in ordered_part.blocked_by_parts))
        driven = _driven_journeys(part.criteria, constraints.journeys)
        landed_after[part_id] = ancestors_landed | {jid for jid in driven if jid in parent_journeys}
        journeys = tuple(
            replace(
                parent_journeys[journey_id],
                new=parent_journeys[journey_id].new and journey_id not in ancestors_landed,
            )
            for journey_id in driven
            if journey_id in parent_journeys
        )

        spec = LinearChildSpec(
            order=ordered_part.order,
            part_id=part_id,
            source_part_index=part.source_part_index,
            title=part.title,
            body="",
            risk=_child_risk(constraints.risk, part.risk, touches, hold_paths),
            estimate=part.estimate,
            project_id=constraints.project_id,
            team_id=constraints.team_id,
            assignee_id=constraints.assignee_id,
            target_branch=constraints.target_branch,
            labels=constraints.labels,
            touches=touches,
            out_of_scope=constraints.out_of_scope,
            requires=tuple(sorted(set(constraints.requires) | set(part.requires))),
            design_refs=_narrow_design_refs(part.design_refs, approved_refs),
            journeys=journeys,
            blocked_by_parts=ordered_part.blocked_by_parts,
            external_blockers=ordered_part.external_blockers,
        )

        goal = part.goal or "\n".join(constraints.goal)
        if not goal.strip():
            defects.append(
                SplitDefect(
                    "missing-goal",
                    f"{part_id} has no goal and the parent has none",
                    part_id=part_id,
                    field="goal",
                )
            )
            continue

        try:
            rendered = render_linear_child_body(
                spec,
                source_key=source.identifier,
                goal=goal,
                criteria=part.criteria,
                scope=part.scope,
                plan_url=plan.plan_url,
            )
        except ValueError as error:
            defects.append(SplitDefect("child-body-invalid", str(error), part_id=part_id, field="body"))
            continue

        # Intake moves operator steps out of the builder's criteria, so only the body shows what the child claims.
        claims = claims_from_child(part_id, rendered)
        specs.append(
            replace(
                spec,
                body=rendered,
                claims=claims,
                requirement_ids=tuple(sorted({claim.outcome_id for claim in claims})),
                proofs=tuple(sorted({proof_id for claim in claims for proof_id in claim.proof_ids})),
            )
        )

    return ((), tuple(defects)) if defects else (tuple(specs), ())


def _merge_coverage(first: CoverageReport, second: CoverageReport) -> CoverageReport:
    dropped: dict[str, set[str]] = {}
    for outcome_id, proof_ids in (*first.downgraded, *second.downgraded):
        dropped.setdefault(outcome_id, set()).update(proof_ids)
    invalid_deferrals = {*first.invalid_deferrals, *second.invalid_deferrals}
    return CoverageReport(
        missing=tuple(sorted({*first.missing, *second.missing})),
        downgraded=tuple((outcome_id, tuple(sorted(dropped[outcome_id]))) for outcome_id in sorted(dropped)),
        unassigned=tuple(sorted({*first.unassigned, *second.unassigned})),
        unknown=tuple(sorted({*first.unknown, *second.unknown})),
        invalid_deferrals=tuple(sorted(invalid_deferrals)),
        deferred=tuple(sorted({*first.deferred, *second.deferred} - invalid_deferrals)),
    )


def _split_coverage(
    criteria: Iterable[str], children: Sequence[LinearChildSpec], target: LinearSplitTarget
) -> CoverageReport:
    claims = tuple(claim for child in children for claim in child.claims)
    coverage = check_split_claims(claims_from_criteria("parent", criteria), claims, target.deferrals)
    initiative = target.initiative
    if initiative is None or not {child.part_id for child in children} <= {item.id for item in initiative.slices}:
        return coverage
    return _merge_coverage(coverage, check_coverage(initiative, claims, target.deferrals))


def _coverage_gap_message(coverage: CoverageReport) -> str:
    downgraded = tuple(f"{outcome_id} (dropped {', '.join(proofs)})" for outcome_id, proofs in coverage.downgraded)
    gaps = (
        ("missing", coverage.missing),
        ("downgraded", downgraded),
        ("unassigned", coverage.unassigned),
        ("unknown", coverage.unknown),
        ("invalid deferrals", coverage.invalid_deferrals),
    )
    named = "; ".join(f"{name} {', '.join(items)}" for name, items in gaps if items)
    return f"the split does not cover its requirements: {named}"


def _target_defects(source: LinearIssueSnapshot, target: LinearSplitTarget) -> tuple[SplitDefect, ...]:
    project, intake = target.project, target.project.intake
    defects: list[SplitDefect] = []

    def reject(code: str, message: str, field: str) -> None:
        defects.append(SplitDefect(code, message, field=field))

    if target.factory.tickets != "linear":
        reject("tickets-not-linear", f"the factory takes {target.factory.tickets!r} tickets, not Linear", "tickets")
    if source.repo.casefold() != project.repo.casefold():
        reject("repo-mismatch", f"the source is in {source.repo!r} and the target is {project.repo!r}", "repo")
    if source.project_id is None or source.project_id not in project.linear_project_ids:
        message = f"Linear project {source.project_id!r} is not configured for {project.repo}"
        reject("unconfigured-project", message, "project_id")
    takers = project.linear_takers(source.project_id)
    if takers is not None and source.assignee_id not in takers:
        message = f"assignee {source.assignee_id!r} is not one this factory takes tickets from in the project"
        reject("assignee-not-taker", message, "assignee_id")
    if source.state_type in _CLOSED_STATE_TYPES:
        reject("source-closed", f"{source.identifier} is already {source.state_type}", "state_type")
    if not _LINEAR_KEY.fullmatch(source.identifier):
        reject("invalid-source-key", f"{source.identifier!r} is not a Linear issue key", "identifier")

    child_state = target.target_child_state
    intake_states = () if intake is None else (intake.linear_state, intake.natural_linear_state)
    if child_state is not None and child_state.casefold() in {state.casefold() for state in intake_states if state}:
        message = f"child state {child_state!r} is an intake state, so children would start before a decision"
        reject("child-state-intake", message, "target_child_state")
    if target.target_child_state_type in _CLOSED_STATE_TYPES:
        message = f"child state {child_state!r} is a {target.target_child_state_type} state"
        reject("child-state-closed", message, "target_child_state_type")

    described = parse_intake(source.description, source.labels).target_branch
    if source.target_branch and described and source.target_branch != described:
        message = f"the source targets {source.target_branch!r} but its description says {described!r}"
        reject("target-branch-mismatch", message, "target_branch")
    return tuple(defects)


def _freshness_defects(
    source: LinearIssueSnapshot, plan: LinearPlanSnapshot, binding: SourceRevisionBinding, target: LinearSplitTarget
) -> tuple[SplitDefect, ...]:
    defects: list[SplitDefect] = []
    if target.expected_source_updated_at is not None and target.expected_source_updated_at != source.updated_at:
        defects.append(SplitDefect("stale-source", "the source update time has changed", field="updated_at"))
    if target.expected_source_revision is not None and target.expected_source_revision != binding.intent_revision:
        defects.append(
            SplitDefect("stale-source-revision", "the source intent revision has changed", field="intent_revision")
        )
    for name, captured, current in (
        ("source_updated_at", plan.source_updated_at, source.updated_at),
        ("source_description_sha256", plan.source_description_sha256, binding.description_sha256),
        ("source_intent_revision", plan.source_intent_revision, binding.intent_revision),
    ):
        if captured is not None and captured != current:
            message = f"the plan's {name} differs from the current source"
            defects.append(SplitDefect("plan-captured-older-revision", message, field=name))

    def timestamp(value: str, name: str) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed
        message = f"{name} must be an ISO timestamp with a time zone"
        defects.append(SplitDefect("invalid-timestamp", message, field=name))
        return None

    updated = timestamp(source.updated_at, "updated_at")
    created = timestamp(plan.created_at, "created_at")
    if updated is not None and created is not None and updated > created:
        message = "the source changed after the plan was created"
        defects.append(SplitDefect("source-updated-after-plan", message, field="updated_at"))
    if plan.edited_at is not None:
        defects.append(SplitDefect("plan-edited", "the plan comment was edited", field="edited_at"))
    return tuple(defects)


def _restriction_defects(
    source: LinearIssueSnapshot,
    ordered: Sequence[OrderedSplitPart],
    children: Sequence[LinearChildSpec],
    constraints: ParentConstraints,
    target: LinearSplitTarget,
) -> tuple[SplitDefect, ...]:
    defects = [
        SplitDefect("parent-intake-defect", f"{defect.code}: {defect.reason}", field="description")
        for defect in parse_intake(source.description, source.labels).defects
    ]
    approved = set(approved_design_refs(constraints.design_refs))
    for item in ordered:
        touches, _ = _narrow_touches(item.part.touches, constraints.touches)
        widened = sorted(set(item.part.touches or ()) - set(touches))
        if touches and widened:
            message = f"{item.part_id} touches paths outside the parent's `Touches:`: {', '.join(widened)}"
            defects.append(SplitDefect("touches-widened", message, part_id=item.part_id, field="touches"))
        if unapproved := [ref for ref in item.part.design_refs or () if ref not in approved]:
            message = f"{item.part_id} names design refs the parent does not approve: {', '.join(unapproved)}"
            defects.append(SplitDefect("unapproved-design-ref", message, part_id=item.part_id, field="design_refs"))

    parts = {item.part_id: item.part for item in ordered}
    parent_globs = touches_globs(source.description)
    qa_paths = () if target.factory.qa is None else target.factory.qa.paths
    for child in children:
        part = parts[child.part_id]
        if part.risk == "low" and child.risk == "high":
            message = f"{child.part_id} says `Risk: low`, but the parent is high risk and its paths are not low risk"
            defects.append(SplitDefect("risk-downgrade", message, part_id=child.part_id, field="risk"))
        globs = parent_globs if part.touches is None else touches_globs(part.touches_text)
        if child.touches:
            writes = {glob for path in child.touches for glob in globs.get(path, {path})}
        else:
            prose = SplitPart(part.title, part.criteria, part.estimate, None, scope=part.scope, goal=part.goal)
            writes = {*split_write_paths(prose, include_goal=True, as_globs=True), *globs.get("", ())}
        writes_qa_path = any(_touches_overlap(path, qa_path) for path in writes for qa_path in qa_paths)
        if writes_qa_path and all(qa_tag(criterion) is None for criterion in part.criteria):
            message = f"{child.part_id} covers `qa.paths` ({', '.join(qa_paths)}) but has no `qa:` criterion"
            defects.append(SplitDefect("qa-paths-without-qa", message, part_id=child.part_id, field="criteria"))
    return tuple(defects)


def _without_label(criterion: str) -> str:
    match = _AC_LABEL.match(criterion)
    if match is None:
        return criterion
    rest = criterion[match.end() :]
    if match["mark"]:
        rest = rest.replace(match["mark"], "", 1)
    before, colon, text = rest.partition(":")
    return text.strip() if colon and not before.strip() else criterion


def _requirement_ids(criteria: Iterable[str]) -> tuple[str, ...]:
    unlabelled = tuple(Criterion("", _without_label(criterion)) for criterion in criteria)
    evidence = CriteriaEvidence("", None, "issue", None, "", unlabelled, None)
    return tuple(requirement.id for requirement in freeze(evidence).requirements)


def _orphaned_criteria(criteria: Iterable[str], children: Sequence[LinearChildSpec]) -> tuple[SplitDefect, ...]:
    untagged = [criterion for criterion in criteria if not claims_from_criteria("parent", (criterion,))]
    carried = _requirement_ids(item for child in children for item in parse_intake(child.body, ()).criteria)
    return tuple(
        SplitDefect("orphaned-criterion", f"no part carries the parent criterion {criterion!r}", field="criteria")
        for criterion, requirement_id in zip(untagged, _requirement_ids(untagged), strict=True)
        if requirement_id not in carried
    )


def preview_linear_split(
    source: LinearIssueSnapshot, plan: LinearPlanSnapshot, target: LinearSplitTarget
) -> LinearSplitPreviewResult:
    """Return a read-only split proposal for an oversized plan, or no proposal and every defect found.

    Either way the split stays `waiting-max-size` until the operator decides.
    """
    if not isinstance(plan, LinearPlanSnapshot):
        raise TypeError(f"plan must be a LinearPlanSnapshot, got {type(plan).__name__}")
    constraints = parent_constraints(source, target)
    exclusions = () if target.initiative is None else tuple(item.text for item in target.initiative.exclusions)
    binding = source_revision_binding(source, plan, exclusions=exclusions)
    criteria = parse_intake(source.description, source.labels).criteria

    summary, size_defects = over_size_summary(binding, len(criteria), target.factory)
    defects = list(size_defects)

    depths, depth_defects = split_depths(source.identifier, target)
    defects += depth_defects
    if depths is not None and depths[0] >= depths[2]:
        message = f"{source.identifier} is at split depth {depths[0]} and the limit is {depths[2]}"
        defects.append(SplitDefect("split-depth-exceeded", message, field="ancestry"))
    defects += _target_defects(source, target)
    defects += _freshness_defects(source, plan, binding, target)

    ordered: tuple[OrderedSplitPart, ...] = ()
    children: tuple[LinearChildSpec, ...] = ()
    edges: tuple[NativeBlockerEdge, ...] = ()
    coverage: CoverageReport | None = None
    raw_parts, parse_defects = parse_linear_split_parts(plan.plan_text)
    defects += parse_defects
    if raw_parts:
        ordered, edges, order_defects = order_linear_split_parts(raw_parts, source.blocked_by)
        defects += order_defects
        children, build_defects = build_linear_child_specs(source, plan, target, ordered, constraints)
        defects += build_defects
    defects += _restriction_defects(source, ordered, children, constraints, target)
    if children:
        coverage = _split_coverage(criteria, children, target)
        if not coverage.ok:
            defects.append(SplitDefect("coverage-gap", _coverage_gap_message(coverage), field="coverage"))
        defects += _orphaned_criteria(criteria, children)

    if defects or summary is None or depths is None or coverage is None:
        return LinearSplitPreviewResult(
            ok=False, proposal=None, defects=tuple(defects), coverage=coverage, binding=binding
        )
    source_depth, child_depth, max_depth = depths
    proposal = LinearSplitProposal(
        binding=binding,
        children=children,
        blocker_edges=edges,
        coverage=coverage,
        fingerprint=proposal_fingerprint(
            binding=binding,
            children=children,
            blocker_edges=edges,
            coverage=coverage,
            source_split_depth=source_depth,
            child_split_depth=child_depth,
            split_max_depth=max_depth,
            target=target,
        ),
        over_size_summary=summary,
        source_split_depth=source_depth,
        child_split_depth=child_depth,
        split_max_depth=max_depth,
    )
    return LinearSplitPreviewResult(ok=True, proposal=proposal, defects=(), coverage=coverage, binding=binding)


def verify_proposal_freshness(
    proposal: LinearSplitProposal, *, source: LinearIssueSnapshot, plan: LinearPlanSnapshot, target: LinearSplitTarget
) -> tuple[SplitDefect, ...]:
    if not isinstance(proposal, LinearSplitProposal):
        raise TypeError(f"proposal must be a LinearSplitProposal, got {type(proposal).__name__}")
    rerun = preview_linear_split(source, plan, target)
    if rerun.proposal is None:
        return rerun.defects
    content_fingerprint = proposal_fingerprint(
        binding=proposal.binding,
        children=proposal.children,
        blocker_edges=proposal.blocker_edges,
        coverage=proposal.coverage,
        source_split_depth=proposal.source_split_depth,
        child_split_depth=proposal.child_split_depth,
        split_max_depth=proposal.split_max_depth,
        target=target,
    )
    if proposal.fingerprint != rerun.proposal.fingerprint or proposal.fingerprint != content_fingerprint:
        return (SplitDefect("stale-proposal", "the proposal no longer matches its inputs", field="fingerprint"),)
    return ()


@dataclass(frozen=True)
class LinearSplitDecision:
    source_issue_id: str
    plan_comment_id: str
    fingerprint: str
    decided_by: str
    decision_comment_id: str
    decided_at: str

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            _require_line(value, name)


@dataclass(frozen=True)
class LinearChildMarker:
    source_issue_id: str
    fingerprint: str
    part_id: str

    def __post_init__(self) -> None:
        _require_match(self.source_issue_id, "source_issue_id", _MARKER_SOURCE)
        _require_match(self.fingerprint, "fingerprint", _SHA256)
        _require_match(self.part_id, "part_id", _PART_ID)


@dataclass(frozen=True)
class ReturnedLinearChild:
    """A child issue as Linear returned it, unchecked: `verify_linear_child` turns a bad value into a defect."""

    issue_id: str | None
    identifier: str | None
    title: str | None
    description: str | None
    project_id: str | None
    team_id: str | None
    assignee_id: str | None
    git_branch_name: str | None


def decision_defects(
    decision: LinearSplitDecision, proposal: LinearSplitProposal, approvals: Approvals
) -> tuple[SplitDefect, ...]:
    """Return every reason the decision does not approve this exact proposal."""
    if not isinstance(decision, LinearSplitDecision):
        raise TypeError(f"decision must be a LinearSplitDecision, got {type(decision).__name__}")
    if not isinstance(proposal, LinearSplitProposal):
        raise TypeError(f"proposal must be a LinearSplitProposal, got {type(proposal).__name__}")
    if not isinstance(approvals, Approvals):
        raise TypeError(f"approvals must be an Approvals, got {type(approvals).__name__}")
    defects: list[SplitDefect] = []
    if not approvals.may_approve_linear(decision.decided_by):
        message = f"{decision.decided_by!r} is not a trusted Linear approver"
        defects.append(SplitDefect("untrusted-decision-author", message, field="decided_by"))
    for code, name, expected in (
        ("decision-source-mismatch", "source_issue_id", proposal.binding.issue_id),
        ("decision-plan-comment-mismatch", "plan_comment_id", proposal.binding.plan_comment_id),
        ("decision-fingerprint-mismatch", "fingerprint", proposal.fingerprint),
    ):
        decided = getattr(decision, name)
        if decided != expected:
            message = f"the decision names {name} {decided!r} and the proposal has {expected!r}"
            defects.append(SplitDefect(code, message, field=name))
    return tuple(defects)


def child_marker_prefix(source_issue_id: str) -> str:
    """Return the text that starts the marker of every child split from this source issue."""
    return f"<!-- orch-linear-split source={_require_match(source_issue_id, 'source_issue_id', _MARKER_SOURCE)} "


def child_marker(source_issue_id: str, fingerprint: str, part_id: str) -> str:
    marker = LinearChildMarker(source_issue_id, fingerprint, part_id)
    return f"{child_marker_prefix(marker.source_issue_id)}proposal={marker.fingerprint} part={marker.part_id} -->"


def parse_child_marker(text: str) -> LinearChildMarker | None:
    """Return the marker that `text` is exactly, or None."""
    match = _CHILD_MARKER.fullmatch(_require_str(text, "text"))
    if match is None:
        return None
    try:
        return LinearChildMarker(*match.groups())
    except ValueError:
        return None


def find_child_markers(description: str) -> tuple[tuple[LinearChildMarker, ...], tuple[str, ...]]:
    """Return the markers on lines of their own outside code, then the marker lines that do not parse."""
    markers: list[LinearChildMarker] = []
    malformed: list[str] = []
    for line in unfenced_lines(_require_str(description, "description")):
        if _CHILD_MARKER_LINE.match(line):
            marker = parse_child_marker(line)
            if marker is None:
                malformed.append(line)
            else:
                markers.append(marker)
    return tuple(markers), tuple(malformed)


def _returned_child(raw: Mapping[str, Any], part_id: str) -> ReturnedLinearChild | SplitDefect:
    fields: dict[str, Any] = {}
    for name, keys in _RETURNED_KEYS.items():
        values = []
        for key in (key for key in keys if key in raw):
            value = raw[key]
            if key in _RETURNED_OBJECTS and value is not None:
                if not isinstance(value, Mapping) or not _nonempty(value.get("id")):
                    message = f"the returned {key} is neither null nor an object with an id"
                    return SplitDefect("malformed-child-response", message, part_id=part_id, field=name)
                value = value["id"]
            values.append(value)
        if not values or any(value != values[0] for value in values):
            message = f"the returned issue has {'conflicting' if values else 'no'} {' and '.join(keys)}"
            return SplitDefect("malformed-child-response", message, part_id=part_id, field=name)
        fields[name] = values[0]
    return ReturnedLinearChild(**fields)


def verify_linear_child(
    spec: LinearChildSpec, returned: ReturnedLinearChild | Mapping[str, Any], marker: str, project: Project
) -> str | SplitDefect:
    """Return the created child's branch name exactly as Linear gave it, or the first defect found.

    `returned` may be a GraphQL issue node whose query aliases `branchName` to `gitBranchName`.
    `marker` is the marker the child was created with.
    """
    if not isinstance(spec, LinearChildSpec):
        raise TypeError(f"spec must be a LinearChildSpec, got {type(spec).__name__}")
    if not isinstance(returned, (ReturnedLinearChild, Mapping)):
        raise TypeError(f"returned must be a ReturnedLinearChild or a Mapping, got {type(returned).__name__}")
    if not isinstance(project, Project):
        raise TypeError(f"project must be a Project, got {type(project).__name__}")

    def reject(code: str, message: str, field: str) -> SplitDefect:
        return SplitDefect(code, message, part_id=spec.part_id, field=field)

    expected = parse_child_marker(marker)
    if expected is None or expected.part_id != spec.part_id:
        return reject("invalid-child-marker", f"{marker!r} is not a marker for {spec.part_id}", "marker")
    child = _returned_child(returned, spec.part_id) if isinstance(returned, Mapping) else returned
    if isinstance(child, SplitDefect):
        return child

    if not _nonempty(child.issue_id) or child.issue_id != child.issue_id.strip():
        return reject("invalid-child-id", f"{child.issue_id!r} is not a Linear issue id", "issue_id")
    if not isinstance(child.identifier, str) or not _LINEAR_KEY.fullmatch(child.identifier):
        return reject("invalid-child-key", f"{child.identifier!r} is not a Linear issue key", "identifier")

    def mismatch(code: str, name: str) -> SplitDefect:
        message = f"{child.identifier} has {name} {getattr(child, name)!r}, not {getattr(spec, name)!r}"
        return reject(code, message, name)

    if not isinstance(child.project_id, str) or child.project_id not in project.linear_project_ids:
        message = f"Linear project {child.project_id!r} is not configured for {project.repo}"
        return reject("child-project-out-of-scope", message, "project_id")
    if child.project_id != spec.project_id:
        return mismatch("child-project-mismatch", "project_id")
    if not _nonempty(child.team_id) or child.team_id != spec.team_id:
        return mismatch("child-team-mismatch", "team_id")
    takers = project.linear_takers(child.project_id)
    assigned = child.assignee_id is None or _nonempty(child.assignee_id)
    if not assigned or (takers is not None and child.assignee_id not in takers):
        message = f"assignee {child.assignee_id!r} is not one this factory takes tickets from in the project"
        return reject("child-assignee-out-of-scope", message, "assignee_id")
    if child.assignee_id != spec.assignee_id:
        return mismatch("child-assignee-mismatch", "assignee_id")
    if child.title != spec.title:
        return mismatch("child-title-mismatch", "title")

    markers, malformed = find_child_markers(child.description if isinstance(child.description, str) else "")
    if malformed:
        return reject("child-marker-malformed", f"{child.identifier} has the marker {malformed[0]!r}", "description")
    if not markers:
        return reject("child-marker-missing", f"{child.identifier} has no child marker", "description")
    if len(markers) > 1:
        message = f"{child.identifier} has {len(markers)} child markers"
        return reject("child-marker-ambiguous", message, "description")
    if markers[0] != expected:
        return reject("child-marker-mismatch", f"{child.identifier} has the marker of another child", "description")

    problem = validate_linear_branch(child.git_branch_name, issue_key=child.identifier)
    if problem is not None:
        return reject("invalid-child-branch", problem, "git_branch_name")
    return child.git_branch_name


@dataclass(frozen=True)
class CreatedLinearChild:
    part_id: str
    linear_id: str
    identifier: str
    branch: str
    adopted: bool

    def __post_init__(self) -> None:
        _require_match(self.part_id, "part_id", _PART_ID)
        linear_id = _require_nonempty(self.linear_id, "linear_id")
        if linear_id != linear_id.strip():
            raise ValueError(f"linear_id must not have surrounding whitespace, got {linear_id!r}")
        _require_match(self.identifier, "identifier", _LINEAR_KEY)
        problem = validate_linear_branch(_require_str(self.branch, "branch"), issue_key=self.identifier)
        if problem is not None:
            raise ValueError(problem)
        _require_bool(self.adopted, "adopted")


@dataclass(frozen=True)
class LinearSplitCreateResult:
    children: tuple[CreatedLinearChild, ...] = ()
    relations_added: tuple[str, ...] = ()
    stopped: SplitDefect | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", _freeze_items(self.children, "children", CreatedLinearChild))
        object.__setattr__(self, "relations_added", _freeze_items(self.relations_added, "relations_added", str))
        for relation_id in self.relations_added:
            _require_nonempty(relation_id, "relations_added")
        if self.stopped is not None and not isinstance(self.stopped, SplitDefect):
            raise TypeError(f"stopped must be a SplitDefect or None, got {type(self.stopped).__name__}")

    @property
    def ok(self) -> bool:
        return self.stopped is None


class LinearTeamScopeLike(Protocol):
    def state(self, name: str) -> tuple[str, str]: ...
    def label_ids(self, names: Sequence[str]) -> tuple[str, ...]: ...


class LinearSplitClient(Protocol):
    def linear_split_source(
        self, issue_id: str, plan_comment_id: str
    ) -> tuple[LinearIssueSnapshot, LinearPlanSnapshot]: ...
    def linear_team_scope(self, team_id: str) -> LinearTeamScopeLike: ...
    def linear_split_children(self, source_issue_id: str) -> Sequence[Mapping[str, Any]]: ...
    def linear_blocks(self, issue_id: str) -> Sequence[str]: ...
    def create_linear_blocks(self, blocker_id: str, blocked_id: str) -> str | object: ...
    def create_linear_issue(
        self,
        team_id: str,
        project_id: str,
        assignee_id: str | None,
        state_id: str,
        label_ids: Sequence[str],
        title: str,
        description: str,
    ) -> Mapping[str, Any] | object: ...


def _resolve_external_blocker_id(client: LinearSplitClient, key: str) -> str | SplitDefect:
    def unresolved(message: str) -> SplitDefect:
        return SplitDefect("unresolved-external-blocker", message, field="external_blockers")

    if not isinstance(key, str) or not _LINEAR_KEY.fullmatch(key):
        return unresolved("invalid external blocker key")

    message = f"could not resolve external blocker {key}"
    try:
        lookup = getattr(client, "linear_issue_id", None)
        if callable(lookup):
            issue = lookup(key)
        else:
            source = getattr(client, "source")
            document = source._linear_request({"query": LINEAR_ISSUE_ID_QUERY, "variables": {"issue": key}})
            if not isinstance(document, Mapping) or "errors" in document:
                return unresolved(message)
            data = document.get("data")
            issue = data.get("issue") if isinstance(data, Mapping) else None
        if isinstance(issue, Mapping) and issue.get("identifier") == key:
            issue_id = issue.get("id")
            if isinstance(issue_id, str) and issue_id and issue_id == issue_id.strip():
                return issue_id
    except Exception as exc:
        return unresolved(f"{message} ({type(exc).__name__})")
    return unresolved(message)


def _blocker_edge_defect(
    proposal: LinearSplitProposal, specs_by_part: Mapping[str, LinearChildSpec]
) -> SplitDefect | None:
    for edge in proposal.blocker_edges:
        blocked = edge.blocked_part_id
        if blocked not in specs_by_part:
            return SplitDefect("invalid-blocker-edge", "unknown blocked part", field="blocked_part_id")
        if edge.blocker_part_id is not None and edge.blocker_part_id not in specs_by_part:
            return SplitDefect("invalid-blocker-edge", "unknown blocker part", blocked, "blocker_part_id")
        if edge.blocker_issue_key is not None and not _LINEAR_KEY.fullmatch(edge.blocker_issue_key):
            return SplitDefect("invalid-blocker-edge", "invalid external blocker key", blocked, "blocker_issue_key")
        if edge.blocker_part_id == blocked:
            return SplitDefect("self-blocker-edge", "a part cannot block itself", blocked, "blocker_edges")
    return None


def _is_named_type(value: object, name: str) -> bool:
    return any(cls.__name__ == name for cls in type(value).__mro__)


def _marker_names_source(line: str, source_issue_id: str) -> bool:
    return re.search(rf"(?i)\bsource={re.escape(source_issue_id)}(?=\s|-->|$)", line) is not None


def _description_with_marker(body: str, marker: str) -> str:
    trimmed = body.rstrip("\n")
    return f"{trimmed}\n\n{marker}\n" if trimmed else f"{marker}\n"


def _ordered_children(
    proposal: LinearSplitProposal, resolved: Mapping[str, CreatedLinearChild]
) -> tuple[CreatedLinearChild, ...]:
    return tuple(resolved[child.part_id] for child in proposal.children if child.part_id in resolved)


def _verified_child(
    spec: LinearChildSpec,
    returned: Mapping[str, Any],
    marker: str,
    project: Project,
    *,
    adopted: bool,
) -> CreatedLinearChild | SplitDefect:
    branch = verify_linear_child(spec, returned, marker, project)
    if isinstance(branch, SplitDefect):
        return branch
    parsed = _returned_child(returned, spec.part_id)
    if isinstance(parsed, SplitDefect):
        return parsed
    assert parsed.issue_id is not None and parsed.identifier is not None
    return CreatedLinearChild(
        part_id=spec.part_id,
        linear_id=parsed.issue_id,
        identifier=parsed.identifier,
        branch=branch,
        adopted=adopted,
    )


def _reconcile_children(
    proposal: LinearSplitProposal,
    client: LinearSplitClient,
    project: Project,
    specs_by_part: Mapping[str, LinearChildSpec],
) -> dict[str, CreatedLinearChild] | SplitDefect:
    source_issue_id = proposal.binding.issue_id
    try:
        nodes = client.linear_split_children(source_issue_id)
    except Exception as exc:
        msg = f"could not read existing Linear split children ({type(exc).__name__})"
        return SplitDefect("reconcile-read-failed", msg, field="children")
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes, bytearray)):
        return SplitDefect("reconcile-malformed-child", "existing Linear split children response is not a sequence", field="children")

    adopted: dict[str, CreatedLinearChild] = {}
    seen_ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, Mapping):
            return SplitDefect("reconcile-malformed-child", "existing child node is not a mapping", field="children")
        description = node.get("description")
        if not isinstance(description, str):
            return SplitDefect("reconcile-malformed-child", "existing child node has an unreadable description", field="description")
        markers, malformed = find_child_markers(description)
        if any(_marker_names_source(line, source_issue_id) for line in malformed):
            return SplitDefect("reconcile-malformed-marker", "existing child has a malformed split marker for this source", field="description")
        source_markers = tuple(marker for marker in markers if marker.source_issue_id == source_issue_id)
        if not source_markers:
            continue
        if len(markers) > 1:
            return SplitDefect("reconcile-ambiguous-marker", "existing child carries multiple split markers", field="description")
        found = source_markers[0]
        if found.fingerprint != proposal.fingerprint:
            msg = f"existing child marker names proposal {found.fingerprint!r}, not {proposal.fingerprint!r}"
            return SplitDefect("reconcile-foreign-fingerprint", msg, part_id=found.part_id, field="description")
        spec = specs_by_part.get(found.part_id)
        if spec is None:
            return SplitDefect("reconcile-unknown-part", f"existing child marker names unknown part {found.part_id!r}", part_id=found.part_id, field="description")
        if found.part_id in adopted:
            return SplitDefect("reconcile-duplicate-child", f"multiple existing children match {found.part_id}", part_id=found.part_id, field="description")
        expected_marker = child_marker(source_issue_id, proposal.fingerprint, spec.part_id)
        verified = _verified_child(spec, node, expected_marker, project, adopted=True)
        if isinstance(verified, SplitDefect):
            return verified
        if verified.linear_id in seen_ids:
            msg = f"{verified.identifier} shares an issue id with another reconciled child"
            return SplitDefect("reconcile-duplicate-child", msg, part_id=spec.part_id, field="issue_id")
        seen_ids.add(verified.linear_id)
        adopted[spec.part_id] = verified
    return adopted


def _resolve_child_write_inputs(
    child: LinearChildSpec, target: LinearSplitTarget, client: LinearSplitClient
) -> tuple[str, str, str, tuple[str, ...]] | SplitDefect:
    def reject(code: str, message: str, field: str) -> SplitDefect:
        return SplitDefect(code, message, part_id=child.part_id, field=field)

    if not _nonempty(child.team_id):
        return reject("missing-child-team", f"{child.part_id} has no team_id", "team_id")
    assert child.team_id is not None
    if not isinstance(child.project_id, str) or child.project_id not in target.project.linear_project_ids:
        return reject("child-project-out-of-scope", f"Linear project {child.project_id!r} is not configured for {target.project.repo}", "project_id")
    takers = target.project.linear_takers(child.project_id)
    if takers is not None and child.assignee_id not in takers:
        return reject("child-assignee-out-of-scope", f"assignee {child.assignee_id!r} is not one this factory takes tickets from in the project", "assignee_id")
    if not _nonempty(target.target_child_state):
        return reject("missing-target-child-state", "target_child_state must be set before creating Linear split children", "target_child_state")
    assert target.target_child_state is not None
    try:
        scope = client.linear_team_scope(child.team_id)
    except Exception as exc:
        return reject("team-scope-read-failed", f"could not read Linear team scope ({type(exc).__name__})", "team_id")
    try:
        state_id, live_type = scope.state(target.target_child_state)
    except Exception as exc:
        return reject("child-state-unresolved", f"could not resolve target child state ({type(exc).__name__})", "target_child_state")
    if not _nonempty(state_id) or state_id != state_id.strip() or not _nonempty(live_type):
        return reject("child-state-unresolved", "resolved target child state is invalid", "target_child_state")
    if live_type in _CLOSED_STATE_TYPES:
        return reject("child-state-closed", f"child state {target.target_child_state!r} is a {live_type} state", "target_child_state")
    if target.target_child_state_type is not None and live_type != target.target_child_state_type:
        msg = f"child state {target.target_child_state!r} has type {live_type!r}, not {target.target_child_state_type!r}"
        return reject("child-state-type-mismatch", msg, "target_child_state_type")
    try:
        label_ids = _freeze_items(scope.label_ids(child.labels), "label_ids", str)
    except Exception as exc:
        return reject("child-labels-unresolved", f"could not resolve child labels ({type(exc).__name__})", "labels")
    if any(not _nonempty(label_id) or label_id != label_id.strip() for label_id in label_ids):
        return reject("child-labels-unresolved", "resolved child label id is invalid", "labels")
    return child.team_id, child.project_id, state_id, label_ids


def _check_resolved_drift(
    resolved: Mapping[str, CreatedLinearChild],
    reconciled: Mapping[str, CreatedLinearChild],
) -> SplitDefect | None:
    for part_id, prior in resolved.items():
        current = reconciled.get(part_id)
        if current is None or (current.linear_id, current.identifier, current.branch) != (
            prior.linear_id,
            prior.identifier,
            prior.branch,
        ):
            msg = f"previously verified child {part_id} changed during reconciliation"
            return SplitDefect("reconcile-drift", msg, part_id=part_id, field="children")
    return None


def _reconcile_before_create(
    proposal: LinearSplitProposal,
    resolved: dict[str, CreatedLinearChild],
    client: LinearSplitClient,
    project: Project,
    specs_by_part: Mapping[str, LinearChildSpec],
) -> SplitDefect | None:
    reconciled = _reconcile_children(proposal, client, project, specs_by_part)
    if isinstance(reconciled, SplitDefect):
        return reconciled
    if (drift := _check_resolved_drift(resolved, reconciled)) is not None:
        return drift
    for part_id, found in reconciled.items():
        resolved.setdefault(part_id, found)
    return None


class _CoordinationError(OSError):
    """Cross-process coordination state could not be opened or read safely."""


def _coordination_dir() -> Path:
    raw = os.environ.get("ORCH_STATE_DIR", "").strip()
    if raw:
        directory = Path(raw) / "linear-split-create"
    else:
        directory = Path(tempfile.gettempdir()) / f"orch-linear-split-{os.getuid()}"
    os.makedirs(directory, mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    ):
        raise _CoordinationError("coordination directory failed ownership or permission check")
    return directory


def _open_coordination_file(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
        ):
            raise _CoordinationError("coordination file is not an owned regular file")
    except Exception:
        os.close(fd)
        raise
    return fd


def _source_state_path(directory: Path, source_issue_id: str) -> Path:
    digest = hashlib.sha256(source_issue_id.encode("utf-8")).hexdigest()
    return directory / f"s-{digest}.state"


def _lock_path(directory: Path, source_issue_id: str, kind: Literal["p", "r"], keys: tuple[str, ...]) -> Path:
    digest = hashlib.sha256("\0".join((source_issue_id, *keys)).encode("utf-8")).hexdigest()
    return directory / f"{kind}-{digest}.lock"


def _read_epoch(state_fd: int) -> int:
    raw = os.pread(state_fd, 64, 0)
    if not raw:
        return 0
    try:
        text = raw.decode("ascii").strip()
        if not text:
            return 0
        epoch = int(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise _CoordinationError("coordination epoch is unreadable") from exc
    if epoch < 0:
        raise _CoordinationError("coordination epoch is negative")
    return epoch


def _write_epoch(state_fd: int, epoch: int) -> None:
    data = f"{epoch:020d}\n".encode("ascii")
    offset = 0
    while offset < len(data):
        written = os.pwrite(state_fd, data[offset:], offset)
        if written <= 0:
            raise _CoordinationError("coordination epoch write failed")
        offset += written


def _begin_lock_lookup(source_issue_id: str, kind: Literal["p", "r"], keys: tuple[str, ...]) -> int | None:
    directory = _coordination_dir()
    state_fd = _open_coordination_file(_source_state_path(directory, source_issue_id))
    try:
        fcntl.flock(state_fd, fcntl.LOCK_EX)
        lock_fd = _open_coordination_file(_lock_path(directory, source_issue_id, kind, keys))
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
        finally:
            os.close(lock_fd)
        return _read_epoch(state_fd)
    finally:
        os.close(state_fd)


def _claim_lock_create(
    source_issue_id: str, kind: Literal["p", "r"], keys: tuple[str, ...], seen_epoch: int
) -> tuple[Literal["claimed", "stale", "in-flight"], int | None]:
    directory = _coordination_dir()
    state_fd = _open_coordination_file(_source_state_path(directory, source_issue_id))
    try:
        fcntl.flock(state_fd, fcntl.LOCK_EX)
        lock_fd = _open_coordination_file(_lock_path(directory, source_issue_id, kind, keys))
        keep_lock_fd = False
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "in-flight", None
            current_epoch = _read_epoch(state_fd)
            if current_epoch != seen_epoch:
                return "stale", None
            _write_epoch(state_fd, current_epoch + 1)
            keep_lock_fd = True
            return "claimed", lock_fd
        finally:
            if not keep_lock_fd:
                os.close(lock_fd)
    finally:
        os.close(state_fd)


def _settle_unconfirmed_child(
    proposal: LinearSplitProposal,
    child: LinearChildSpec,
    resolved: dict[str, CreatedLinearChild],
    client: LinearSplitClient,
    project: Project,
    specs_by_part: Mapping[str, LinearChildSpec],
    unconfirmed_message: str,
) -> SplitDefect | None:
    reconciled = _reconcile_children(proposal, client, project, specs_by_part)
    if isinstance(reconciled, SplitDefect):
        return reconciled
    if (drift := _check_resolved_drift(resolved, reconciled)) is not None:
        return drift
    if child.part_id not in reconciled:
        if unexpected := sorted(set(reconciled) - set(resolved)):
            msg = f"unexpected child {', '.join(unexpected)} appeared during reconciliation"
            return SplitDefect("reconcile-drift", msg, part_id=unexpected[0], field="children")
        return SplitDefect("write-unconfirmed", unconfirmed_message, part_id=child.part_id, field="create")
    for part_id, found in reconciled.items():
        resolved.setdefault(part_id, found)
    return None


def _outcome_detail(outcome: object, prefix: str) -> str:
    reason = getattr(outcome, "reason", None)
    if not isinstance(reason, str) or not reason.strip():
        return ""
    return f"{prefix}{reason.strip()}"


def _recheck_before_write(
    proposal: LinearSplitProposal,
    decision: LinearSplitDecision,
    client: LinearSplitClient,
    target: LinearSplitTarget,
    approvals: Approvals,
    part_id: str,
) -> SplitDefect | None:
    try:
        source, plan = client.linear_split_source(proposal.binding.issue_id, proposal.binding.plan_comment_id)
    except Exception as exc:
        msg = f"could not re-read Linear split source ({type(exc).__name__})"
        return SplitDefect("source-read-failed", msg, part_id=part_id, field="source")
    if not isinstance(source, LinearIssueSnapshot) or not isinstance(plan, LinearPlanSnapshot):
        return SplitDefect("source-read-failed", "linear_split_source returned unexpected snapshot types", part_id=part_id, field="source")
    defects = decision_defects(decision, proposal, approvals) or verify_proposal_freshness(
        proposal, source=source, plan=plan, target=target
    )
    return defects[0] if defects else None


def _read_existing_blocks(client: LinearSplitClient, blocked_id: str, part_id: str) -> set[str] | SplitDefect:
    def failed(reason: str) -> SplitDefect:
        msg = f"could not read existing Linear blocks ({reason})"
        return SplitDefect("blocks-read-failed", msg, part_id=part_id, field="blocker_edges")

    try:
        blocker_ids = client.linear_blocks(blocked_id)
    except Exception as exc:
        return failed(type(exc).__name__)
    if not isinstance(blocker_ids, Sequence) or isinstance(blocker_ids, (str, bytes, bytearray)):
        return failed("response is not a sequence")
    if any(not _nonempty(blocker_id) or blocker_id != blocker_id.strip() for blocker_id in blocker_ids):
        return failed("response has an invalid issue id")
    return set(blocker_ids)


def _create_blocks_relation(
    client: LinearSplitClient, blocker_id: str, blocked_id: str, part_id: str
) -> str | SplitDefect:
    def defect(code: str, message: str) -> SplitDefect:
        return SplitDefect(code, message, part_id=part_id, field="blocker_edges")

    try:
        outcome = client.create_linear_blocks(blocker_id, blocked_id)
    except Exception as exc:
        if _is_named_type(exc, "ForeignTicketError"):
            return defect("write-refused", "Linear blocks relation was refused (ForeignTicketError)")
        return defect("write-unconfirmed", f"Linear blocks relation was not confirmed ({type(exc).__name__})")
    if isinstance(outcome, str) and outcome and outcome == outcome.strip():
        return outcome
    if _is_named_type(outcome, "LinearWriteRefused"):
        return defect("write-refused", f"Linear blocks relation was refused{_outcome_detail(outcome, ': ')}")
    if _is_named_type(outcome, "LinearWriteUnconfirmed"):
        detail = _outcome_detail(outcome, " (")
        return defect("write-unconfirmed", f"Linear blocks relation was not confirmed{detail}{')' if detail else ''}")
    return defect("write-unconfirmed", f"Linear blocks relation returned unexpected {type(outcome).__name__}")


def _blocker_drift(existing: set[str], reread: set[str], required: Sequence[str], part_id: str) -> SplitDefect | None:
    if existing.intersection(required) - reread:
        msg = "a required Linear blocks relation disappeared during reconciliation"
        return SplitDefect("reconcile-drift", msg, part_id=part_id, field="blocker_edges")
    return None


def _claim_blocker_edge(
    proposal: LinearSplitProposal,
    decision: LinearSplitDecision,
    child: CreatedLinearChild,
    blocker_id: str,
    existing: set[str],
    required: Sequence[str],
    *,
    client: LinearSplitClient,
    target: LinearSplitTarget,
    approvals: Approvals,
) -> tuple[set[str], int | None] | SplitDefect:
    def defect(code: str, message: str) -> SplitDefect:
        return SplitDefect(code, message, part_id=child.part_id, field="blocker_edges")

    source_issue_id = proposal.binding.issue_id
    edge = (blocker_id, child.linear_id)
    uncoordinated = defect("coordination-lock-failed", f"could not coordinate adding a blocker to {child.part_id}")
    in_flight = defect("concurrent-blocker-create", f"another writer is already adding a blocker to {child.part_id}")

    for _ in range(max(2, len(proposal.children) + len(proposal.blocker_edges) + 1)):
        try:
            seen_epoch = _begin_lock_lookup(source_issue_id, "r", edge)
        except OSError:
            return uncoordinated
        if seen_epoch is None:
            return in_flight
        if stale := _recheck_before_write(proposal, decision, client, target, approvals, child.part_id):
            return stale
        reread = _read_existing_blocks(client, child.linear_id, child.part_id)
        if isinstance(reread, SplitDefect):
            return reread
        if drift := _blocker_drift(existing, reread, required, child.part_id):
            return drift
        existing = reread
        if blocker_id in existing:
            return existing, None
        try:
            claim, lock_fd = _claim_lock_create(source_issue_id, "r", edge, seen_epoch)
        except OSError:
            return uncoordinated
        if claim == "claimed":
            return existing, lock_fd
        if claim == "in-flight":
            return in_flight
    return defect("concurrent-blocker-create", f"concurrent writers changed blockers while adding one to {child.part_id}")


def _add_native_blockers(
    proposal: LinearSplitProposal,
    decision: LinearSplitDecision,
    resolved: Mapping[str, CreatedLinearChild],
    *,
    client: LinearSplitClient,
    target: LinearSplitTarget,
    approvals: Approvals,
) -> LinearSplitCreateResult:
    children = _ordered_children(proposal, resolved)
    relations_added: list[str] = []

    def stop(defect: SplitDefect) -> LinearSplitCreateResult:
        return LinearSplitCreateResult(children=children, relations_added=tuple(relations_added), stopped=defect)

    external_ids: dict[str, str] = {}
    blockers_by_part: dict[str, list[str]] = {}
    for edge in proposal.blocker_edges:
        if edge.blocker_part_id is not None:
            blocker_id = resolved[edge.blocker_part_id].linear_id
        else:
            key = edge.blocker_issue_key
            assert key is not None
            if key not in external_ids:
                external_id = _resolve_external_blocker_id(client, key)
                if isinstance(external_id, SplitDefect):
                    return stop(external_id)
                external_ids[key] = external_id
            blocker_id = external_ids[key]
        part_id = edge.blocked_part_id
        if blocker_id == resolved[part_id].linear_id:
            return stop(SplitDefect("self-blocker-edge", "a part cannot block itself", part_id, "blocker_edges"))
        blockers_by_part.setdefault(part_id, []).append(blocker_id)

    # An external key can name a sibling created by this split, so the preview's cycle check cannot see that edge.
    part_by_id = {child.linear_id: child.part_id for child in children}
    sibling_blockers = {
        part_id: [part_by_id[blocker_id] for blocker_id in blocker_ids if blocker_id in part_by_id]
        for part_id, blocker_ids in blockers_by_part.items()
    }
    try:
        TopologicalSorter(sibling_blockers).prepare()
    except CycleError as error:
        msg = f"created children form a dependency cycle, blocker to blocked: {' -> '.join(error.args[1])}"
        return stop(SplitDefect("dependency-cycle", msg, field="blocker_edges"))

    for child in children:
        if child.part_id not in blockers_by_part:
            continue
        existing = _read_existing_blocks(client, child.linear_id, child.part_id)
        if isinstance(existing, SplitDefect):
            return stop(existing)
        required = blockers_by_part[child.part_id]
        for blocker_id in required:
            if blocker_id in existing:
                continue
            claimed = _claim_blocker_edge(
                proposal, decision, child, blocker_id, existing, required, client=client, target=target, approvals=approvals
            )
            if isinstance(claimed, SplitDefect):
                return stop(claimed)
            existing, lock_fd = claimed
            if lock_fd is None:
                continue
            try:
                relation = _create_blocks_relation(client, blocker_id, child.linear_id, child.part_id)
                if isinstance(relation, str):
                    relations_added.append(relation)
                    existing.add(blocker_id)
                    continue
                if relation.code != "write-unconfirmed":
                    return stop(relation)
                reconciled = _read_existing_blocks(client, child.linear_id, child.part_id)
                if isinstance(reconciled, SplitDefect) or blocker_id not in reconciled:
                    return stop(relation)
                if drift := _blocker_drift(existing, reconciled, required, child.part_id):
                    return stop(drift)
                existing = reconciled
            finally:
                os.close(lock_fd)
    return LinearSplitCreateResult(children=children, relations_added=tuple(relations_added))


def create_linear_split_children(
    proposal: LinearSplitProposal,
    decision: LinearSplitDecision,
    *,
    client: LinearSplitClient,
    target: LinearSplitTarget,
    approvals: Approvals,
    activate: bool = False,
) -> LinearSplitCreateResult:
    """Reconcile and create every child of one approved Linear split proposal, then add its missing native blockers.

    Inactive by default (`activate=False`): returns a private stop defect and sends zero requests.
    """
    if not isinstance(proposal, LinearSplitProposal):
        raise TypeError(f"proposal must be a LinearSplitProposal, got {type(proposal).__name__}")
    if not isinstance(decision, LinearSplitDecision):
        raise TypeError(f"decision must be a LinearSplitDecision, got {type(decision).__name__}")
    if not isinstance(target, LinearSplitTarget):
        raise TypeError(f"target must be a LinearSplitTarget, got {type(target).__name__}")
    if not isinstance(approvals, Approvals):
        raise TypeError(f"approvals must be an Approvals, got {type(approvals).__name__}")
    _require_bool(activate, "activate")

    if not activate:
        return LinearSplitCreateResult(
            stopped=SplitDefect("adapter-inactive", "Linear split child creation is inactive by default", field="activate")
        )

    source_issue_id = proposal.binding.issue_id
    if not _MARKER_SOURCE.fullmatch(source_issue_id):
        msg = f"{source_issue_id!r} cannot be written into a child marker"
        return LinearSplitCreateResult(stopped=SplitDefect("invalid-source-id", msg, field="issue_id"))
    if not _SHA256.fullmatch(proposal.fingerprint):
        msg = f"{proposal.fingerprint!r} is not a sha256 proposal fingerprint"
        return LinearSplitCreateResult(stopped=SplitDefect("invalid-proposal-fingerprint", msg, field="fingerprint"))

    specs_by_part: dict[str, LinearChildSpec] = {}
    for child in proposal.children:
        if not _PART_ID.fullmatch(child.part_id):
            msg = f"{child.part_id!r} is not a valid split part id"
            return LinearSplitCreateResult(stopped=SplitDefect("invalid-child-part", msg, part_id=child.part_id, field="part_id"))
        if child.part_id in specs_by_part:
            msg = f"proposal contains duplicate child part {child.part_id!r}"
            return LinearSplitCreateResult(stopped=SplitDefect("duplicate-child-part", msg, part_id=child.part_id, field="children"))
        specs_by_part[child.part_id] = child

    if defect := _blocker_edge_defect(proposal, specs_by_part):
        return LinearSplitCreateResult(stopped=defect)
    if initial_defects := decision_defects(decision, proposal, approvals):
        return LinearSplitCreateResult(stopped=initial_defects[0])

    reconciled = _reconcile_children(proposal, client, target.project, specs_by_part)
    if isinstance(reconciled, SplitDefect):
        return LinearSplitCreateResult(stopped=reconciled)

    resolved: dict[str, CreatedLinearChild] = dict(reconciled)

    def stop(defect: SplitDefect) -> LinearSplitCreateResult:
        return LinearSplitCreateResult(children=_ordered_children(proposal, resolved), stopped=defect)

    for child in proposal.children:
        if child.part_id in resolved:
            continue

        max_lookup_attempts = max(2, len(proposal.children) + 1)
        claimed_part_fd: int | None = None
        try:
            for _ in range(max_lookup_attempts):
                try:
                    seen_epoch = _begin_lock_lookup(source_issue_id, "p", (child.part_id,))
                except OSError:
                    msg = f"could not coordinate Linear split child creation for {child.part_id}"
                    return stop(SplitDefect("coordination-lock-failed", msg, part_id=child.part_id, field="create"))
                if seen_epoch is None:
                    msg = f"another writer is already creating {child.part_id}"
                    return stop(SplitDefect("concurrent-child-create", msg, part_id=child.part_id, field="create"))

                if stale := _recheck_before_write(proposal, decision, client, target, approvals, child.part_id):
                    return stop(stale)

                write_inputs = _resolve_child_write_inputs(child, target, client)
                if isinstance(write_inputs, SplitDefect):
                    return stop(write_inputs)
                team_id, project_id, state_id, label_ids = write_inputs

                marker = child_marker(source_issue_id, proposal.fingerprint, child.part_id)
                expected_marker = LinearChildMarker(source_issue_id, proposal.fingerprint, child.part_id)
                description = _description_with_marker(child.body, marker)
                rendered_markers, rendered_malformed = find_child_markers(description)
                if rendered_malformed or rendered_markers != (expected_marker,):
                    msg = f"rendered description for {child.part_id} does not carry one clean child marker"
                    return stop(SplitDefect("invalid-child-marker", msg, part_id=child.part_id, field="description"))

                if (
                    reconcile_defect := _reconcile_before_create(
                        proposal, resolved, client, target.project, specs_by_part
                    )
                ) is not None:
                    return stop(reconcile_defect)
                if child.part_id in resolved:
                    break

                try:
                    claim, claimed_part_fd = _claim_lock_create(
                        source_issue_id, "p", (child.part_id,), seen_epoch
                    )
                except OSError:
                    msg = f"could not coordinate Linear split child creation for {child.part_id}"
                    return stop(SplitDefect("coordination-lock-failed", msg, part_id=child.part_id, field="create"))
                if claim == "claimed":
                    break
                if claim == "in-flight":
                    msg = f"another writer is already creating {child.part_id}"
                    return stop(SplitDefect("concurrent-child-create", msg, part_id=child.part_id, field="create"))
            else:
                msg = f"concurrent writers changed children while reconciling {child.part_id}"
                return stop(SplitDefect("concurrent-child-create", msg, part_id=child.part_id, field="create"))

            if child.part_id in resolved:
                continue

            unconfirmed_message: str | None = None
            outcome: object = None
            try:
                outcome = client.create_linear_issue(
                    team_id, project_id, child.assignee_id, state_id, label_ids, child.title, description
                )
            except Exception as exc:
                if _is_named_type(exc, "ForeignTicketError"):
                    return stop(SplitDefect("write-refused", "Linear issue creation was refused (ForeignTicketError)", part_id=child.part_id, field="create"))
                unconfirmed_message = f"Linear issue creation was not confirmed ({type(exc).__name__})"

            if unconfirmed_message is None:
                if _is_named_type(outcome, "LinearWriteRefused"):
                    msg = f"Linear issue creation was refused{_outcome_detail(outcome, ': ')}"
                    return stop(SplitDefect("write-refused", msg, part_id=child.part_id, field="create"))
                if isinstance(outcome, Mapping):
                    verified = _verified_child(child, outcome, marker, target.project, adopted=False)
                    if isinstance(verified, SplitDefect):
                        return stop(verified)
                    if any(prior.linear_id == verified.linear_id for prior in resolved.values()):
                        msg = f"{verified.identifier} returned the same issue id as an earlier child"
                        return stop(SplitDefect("duplicate-child-id", msg, part_id=child.part_id, field="issue_id"))
                    resolved[child.part_id] = verified
                    continue
                if _is_named_type(outcome, "LinearWriteUnconfirmed"):
                    detail = _outcome_detail(outcome, " (")
                    unconfirmed_message = f"Linear issue creation was not confirmed{detail}{')' if detail else ''}"
                else:
                    unconfirmed_message = f"Linear issue creation returned unexpected {type(outcome).__name__}"

            if (
                settle_defect := _settle_unconfirmed_child(
                    proposal, child, resolved, client, target.project, specs_by_part, unconfirmed_message
                )
            ) is not None:
                return stop(settle_defect)
        finally:
            if claimed_part_fd is not None:
                os.close(claimed_part_fd)

    return _add_native_blockers(proposal, decision, resolved, client=client, target=target, approvals=approvals)
