from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from lib.feeder.template import BODY_LIMIT, parse_intake
from lib.feeder_gates import parse_gate_lines
from lib.split_coverage import Claim, CoverageReport, Deferral

if TYPE_CHECKING:
    from lib.factory_md import FactoryConfig
    from lib.initiative_requirements import Initiative
    from lib.journeys import Journey
    from lib.orch_yml import Project

SCHEMA_VERSION = 1
DECISION_STATE = "waiting-max-size"

AncestryKind = Literal["split", "followup"]
_ANCESTRY_KINDS = frozenset(("split", "followup"))
Risk = Literal["low", "high"]
_RISKS = frozenset(("low", "high"))
_LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")
_PART_ID = re.compile(r"part-[1-9][0-9]*")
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


def _optional_nonempty(value: object, name: str) -> str | None:
    return None if value is None else _require_nonempty(value, name)


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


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


def _freeze_ancestry(
    mapping: Mapping[str, Iterable[LinearAncestryEdge]],
) -> MappingProxyType[str, tuple[LinearAncestryEdge, ...]]:
    if not isinstance(mapping, Mapping):
        raise TypeError(f"ancestry must be a Mapping, got {type(mapping).__name__}")
    frozen: dict[str, tuple[LinearAncestryEdge, ...]] = {}
    for key, raw_edges in mapping.items():
        _require_nonempty(key, "ancestry key")
        frozen[key] = _freeze_items(raw_edges, f"ancestry[{key!r}]", LinearAncestryEdge)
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


def _journey_token(journey: Journey) -> str:
    journey_id, new = getattr(journey, "id", None), getattr(journey, "new", None)
    if not isinstance(journey_id, str) or type(new) is not bool:
        raise TypeError(f"journeys items must be Journey, got {type(journey).__name__}")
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
